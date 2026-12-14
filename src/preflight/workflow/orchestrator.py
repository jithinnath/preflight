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
from preflight.workflow.store import WorkflowStore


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
        self._store = store
        self._policy = policy

    async def start(
        self,
        owner_id: str,
        description: str,
        *,
        on_started: Callable[[UUID], None] | None = None,
    ) -> Workflow:
        """Create, claim and run a workflow, returning its first outcome."""
        ready = self._store.create(owner_id, description, policy=self._policy)
        running = self._update(ready, StartAnalysis())
        if on_started is not None:
            on_started(running.id)
        return await self._run(running)

    def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        return self._store.get(owner_id, workflow_id)

    def cancel_waiting(self, owner_id: str, workflow_id: UUID) -> None:
        """Cancel a parked workflow. Active runs are cancelled by their caller."""
        workflow = self.get(owner_id, workflow_id)
        if workflow.state is WorkflowState.AWAITING_ANSWERS:
            self._update(workflow, AnalysisCancelled())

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
        running = self._store.update(
            owner_id,
            workflow_id,
            expected_version=expected_version,
            event=ResumeAnalysis(submission),
        )
        return await self._run(running, on_claimed=on_claimed)

    async def _run(
        self, running: Workflow, *, on_claimed: Callable[[], Awaitable[None]] | None = None
    ) -> Workflow:
        try:
            if on_claimed is not None:
                await on_claimed()
            result = await self._analyze(running.requirement_for_run())
        except asyncio.CancelledError:
            # The synchronous store write cannot be interrupted by further cancellation.
            self._update(running, AnalysisCancelled())
            raise
        except Exception as exc:
            event("analysis.failed", level=logging.WARNING, exception_type=exception_type(exc))
            return self._update(running, AnalysisFailed())
        return self._update(running, AnalysisFinished(result))

    def _update(self, snapshot: Workflow, change: WorkflowEvent) -> Workflow:
        return self._store.update(
            snapshot.owner_id, snapshot.id, expected_version=snapshot.version, event=change
        )
