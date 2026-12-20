import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import UUID

from preflight.diagnostics import event, exception_type
from preflight.llm import LLMRequestError
from preflight.models import AnalysisResult, Requirement
from preflight.repository_config.models import RepositoryBinding
from preflight.workflow.models import (
    AnalysisCancelled,
    AnalysisFailed,
    AnalysisFinished,
    ManagedRepositoryContext,
    ResumeAnalysis,
    StartAnalysis,
    SubmitAnswers,
    Workflow,
    WorkflowEvent,
    WorkflowState,
)
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import TaskIdentity, WorkflowStore, WorkflowVersionConflict


@dataclass(frozen=True)
class ManagedAnalyzer:
    """An invocation's analysis callable and its credential-free repository binding."""

    binding: RepositoryBinding
    analyze: Callable[[Requirement], Awaitable[AnalysisResult]] = field(repr=False)


class InvalidAnalyzer(RuntimeError):
    """The invocation cannot analyze the repository bound to the workflow."""


class WorkflowOrchestrator:
    """Run one fresh analysis per claim with the workflow's repository binding."""

    def __init__(
        self,
        *,
        analyze: Callable[[Requirement], Awaitable[AnalysisResult]],
        store: WorkflowStore,
        policy: ClarificationPolicy,
    ) -> None:
        self._analyze = analyze
        self.store = store
        self._policy = policy

    @staticmethod
    def validate_analyzer(
        owner_id: str,
        managed_context: ManagedRepositoryContext | None,
        managed_analyzer: ManagedAnalyzer | None,
    ) -> None:
        if managed_context is None:
            if managed_analyzer is not None:
                raise InvalidAnalyzer("Operator workflows require the operator analyzer.")
        elif (
            not isinstance(managed_analyzer, ManagedAnalyzer)
            or not callable(managed_analyzer.analyze)
            or managed_context.repository.owner_id != owner_id
            or managed_analyzer.binding != managed_context.repository
        ):
            raise InvalidAnalyzer("Managed workflow execution requires a matching analyzer.")

    async def start(
        self,
        owner_id: str,
        description: str,
        *,
        task: TaskIdentity | None = None,
        on_claimed: Callable[[], Awaitable[None]] | None = None,
        managed_context: ManagedRepositoryContext | None = None,
        managed_analyzer: ManagedAnalyzer | None = None,
    ) -> Workflow:
        self.validate_analyzer(owner_id, managed_context, managed_analyzer)
        ready = await self.store.create(
            owner_id, description, policy=self._policy, task=task, managed_context=managed_context
        )
        running = await self._update(ready, StartAnalysis())
        return await self.run_claimed(
            running, on_claimed=on_claimed, managed_analyzer=managed_analyzer
        )

    async def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        return await self.store.get(owner_id, workflow_id)

    async def cancel_waiting(self, owner_id: str, workflow_id: UUID) -> None:
        """Cancel a parked workflow. Active runs are cancelled by their caller."""
        workflow = await self.get(owner_id, workflow_id)
        if workflow.state is WorkflowState.AWAITING_ANSWERS:
            await self._update(workflow, AnalysisCancelled())

    async def resume(
        self,
        owner_id: str,
        workflow_id: UUID,
        *,
        expected_version: int,
        submission: SubmitAnswers,
        on_claimed: Callable[[], Awaitable[None]] | None = None,
        managed_analyzer: ManagedAnalyzer | None = None,
    ) -> Workflow:
        """Validate and claim the published round before starting another analysis."""
        current = await self.get(owner_id, workflow_id)
        if current.version != expected_version:
            raise WorkflowVersionConflict("The workflow version has changed.")
        self.validate_analyzer(owner_id, current.managed_context, managed_analyzer)
        running = await self.store.update(
            owner_id,
            workflow_id,
            expected_version=expected_version,
            event=ResumeAnalysis(submission),
        )
        return await self.run_claimed(
            running, on_claimed=on_claimed, managed_analyzer=managed_analyzer
        )

    async def run_claimed(
        self,
        running: Workflow,
        *,
        on_claimed: Callable[[], Awaitable[None]] | None = None,
        managed_analyzer: ManagedAnalyzer | None = None,
    ) -> Workflow:
        """Execute a workflow whose running claim has already committed."""
        requirement = running.requirement_for_run()
        analysis_started = False
        try:
            self.validate_analyzer(running.owner_id, running.managed_context, managed_analyzer)
            if on_claimed is not None:
                await on_claimed()
            analysis_started = True
            analyze = self._analyze if managed_analyzer is None else managed_analyzer.analyze
            result = await analyze(requirement)
        except asyncio.CancelledError:
            # Finish recording cancellation even if the caller cancels again.
            write = asyncio.create_task(self._update(running, AnalysisCancelled()))
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            # Observe an exception even if another cancellation won the race.
            if (
                not write.cancelled()
                and (failure := write.exception()) is not None
                and not isinstance(failure, WorkflowVersionConflict)
            ):
                event(
                    "workflow.cancel_write_failed",
                    level=logging.WARNING,
                    exception_type=exception_type(failure),
                )
            raise
        except Exception as exc:
            category = exc.category if isinstance(exc, LLMRequestError) else None
            failed = await self._update(running, AnalysisFailed(category))
            if not analysis_started:
                # Report failures that prevented analysis from starting to the caller.
                raise
            event("analysis.failed", level=logging.WARNING, exception_type=exception_type(exc))
            return failed
        return await self._update(running, AnalysisFinished(result))

    async def _update(self, snapshot: Workflow, change: WorkflowEvent) -> Workflow:
        return await self.store.update(
            snapshot.owner_id, snapshot.id, expected_version=snapshot.version, event=change
        )
