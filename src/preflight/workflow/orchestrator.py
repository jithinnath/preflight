import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from preflight.diagnostics import event, exception_type
from preflight.models import AnalysisResult, Requirement
from preflight.workflow.models import (
    AnalysisCancelled,
    AnalysisFailed,
    AnalysisFinished,
    ResumeAnalysis,
    StartAnalysis,
    SubmitAnswers,
    Workflow,
    WorkflowEvent,
    WorkflowState,
)
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import TaskIdentity, WorkflowStore, WorkflowVersionConflict


class WorkflowOrchestrator:
    """Run one fresh analysis per claim using an operator-configured runtime.

    The analysis callable owns its resources for the duration of the await.
    Callers supply owner IDs from their authenticated context.
    """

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

    async def start(
        self,
        owner_id: str,
        description: str,
        *,
        task: TaskIdentity | None = None,
        on_claimed: Callable[[], Awaitable[None]] | None = None,
    ) -> Workflow:
        """Create, claim and run a workflow, returning its first outcome."""
        ready = await self.store.create(owner_id, description, policy=self._policy, task=task)
        running = await self._update(ready, StartAnalysis())
        return await self.run_claimed(running, on_claimed=on_claimed)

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
    ) -> Workflow:
        """Validate and claim the published round before starting another analysis."""
        running = await self.store.update(
            owner_id,
            workflow_id,
            expected_version=expected_version,
            event=ResumeAnalysis(submission),
        )
        return await self.run_claimed(running, on_claimed=on_claimed)

    async def run_claimed(
        self, running: Workflow, *, on_claimed: Callable[[], Awaitable[None]] | None = None
    ) -> Workflow:
        """Execute a workflow whose running claim has already committed."""
        requirement = running.requirement_for_run()
        analysis_started = False
        try:
            if on_claimed is not None:
                await on_claimed()
            analysis_started = True
            result = await self._analyze(requirement)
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
            failed = await self._update(running, AnalysisFailed())
            if not analysis_started:
                # Preserve a transport failure for the caller after persisting the outcome.
                raise
            event("analysis.failed", level=logging.WARNING, exception_type=exception_type(exc))
            return failed
        return await self._update(running, AnalysisFinished(result))

    async def _update(self, snapshot: Workflow, change: WorkflowEvent) -> Workflow:
        return await self.store.update(
            snapshot.owner_id, snapshot.id, expected_version=snapshot.version, event=change
        )
