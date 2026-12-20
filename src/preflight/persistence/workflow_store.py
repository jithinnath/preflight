from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from uuid import UUID

from a2a.types import Task, TaskState
from asyncpg.exceptions import InterfaceError, PostgresError  # pyright: ignore[reportMissingTypeStubs]
from pydantic import BaseModel, Field, ValidationError
from pydantic_core import PydanticSerializationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from preflight.models import AnalysisFailure, AnalysisResult
from preflight.persistence.schema import TaskReplyRow, TaskRow, TaskWorkflowRow, WorkflowRow
from preflight.workflow.models import (
    ClarificationRound,
    ManagedRepositoryContext,
    ResumeAnalysis,
    SubmitAnswers,
    Workflow,
    WorkflowEvent,
    WorkflowState,
)
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import (
    TaskIdentity,
    TaskWorkflow,
    WorkflowNotFound,
    WorkflowVersionConflict,
)


class WorkflowPersistenceError(RuntimeError):
    """An operation failed at the database boundary."""


@dataclass(frozen=True)
class ReplyReservation:
    task_id: str
    binding: TaskWorkflow
    reply_id: str


class _WorkflowContent(BaseModel):
    original_requirement: str
    policy: ClarificationPolicy
    rounds: tuple[ClarificationRound, ...]
    final_result: AnalysisResult | None
    round_limit_reached: bool
    managed_context: ManagedRepositoryContext | None = Field(
        default=None, exclude_if=lambda context: context is None
    )
    failure_category: AnalysisFailure | None = Field(
        default=None, exclude_if=lambda category: category is None
    )


class PostgresWorkflowStore:
    """Persist owner-scoped workflow snapshots in short transactions."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def create(
        self,
        owner_id: str,
        description: str,
        *,
        policy: ClarificationPolicy,
        task: TaskIdentity | None = None,
        managed_context: ManagedRepositoryContext | None = None,
    ) -> Workflow:
        workflow = Workflow.create(
            owner_id, description, policy=policy, managed_context=managed_context
        )
        async with self._transaction() as session:
            if task is not None:
                existing = await session.scalar(
                    select(TaskRow.state)
                    .where(
                        TaskRow.owner_id == owner_id,
                        TaskRow.task_id == task.task_id,
                        TaskRow.context_id == task.context_id,
                    )
                    .with_for_update()
                )
                if existing != TaskState.TASK_STATE_SUBMITTED:
                    raise WorkflowVersionConflict("The task is no longer submitted.")
                if await session.get(TaskWorkflowRow, (owner_id, task.task_id)) is not None:
                    raise WorkflowVersionConflict("The task already has a workflow.")
            session.add(
                WorkflowRow(
                    owner_id=workflow.owner_id,
                    workflow_id=workflow.id,
                    state=workflow.state.value,
                    version=workflow.version,
                    content=_content(workflow).model_dump(mode="json", warnings="error"),
                )
            )
            if task is not None:
                await session.flush()
                session.add(
                    TaskWorkflowRow(
                        owner_id=owner_id,
                        task_id=task.task_id,
                        context_id=task.context_id,
                        workflow_id=workflow.id,
                        prompt_id="",
                        prompt_version=0,
                    )
                )
        return workflow

    async def find_task(self, owner_id: str, task_id: str) -> TaskWorkflow | None:
        async with self._transaction() as session:
            row = await session.get(TaskWorkflowRow, (owner_id, task_id))
            if row is None:
                return None
            return TaskWorkflow(row.context_id, row.workflow_id, row.prompt_id, row.prompt_version)

    async def record_prompt(
        self, owner_id: str, task_id: str, prompt_id: str, version: int, *, retry: bool = False
    ) -> None:
        async with self._transaction() as session:
            written = await session.scalar(
                update(TaskWorkflowRow)
                .where(TaskWorkflowRow.owner_id == owner_id, TaskWorkflowRow.task_id == task_id)
                .values(prompt_id=prompt_id, prompt_version=version, prompt_retry=retry)
                .returning(TaskWorkflowRow.task_id)
            )
            if written is None:
                raise WorkflowNotFound("Task workflow not found.")

    async def record_reply(self, owner_id: str, task_id: str, reply_id: str) -> bool:
        async with self._transaction() as session:
            # Read via the binding so a foreign or missing task can never admit a reply.
            if (
                await session.get(TaskWorkflowRow, (owner_id, task_id), with_for_update=True)
                is None
            ):
                return False
            admitted = await session.scalar(
                insert(TaskReplyRow)
                .values(owner_id=owner_id, task_id=task_id, reply_id=reply_id)
                .on_conflict_do_nothing()
                .returning(TaskReplyRow.reply_id)
            )
            return admitted is not None

    async def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        async with self._transaction() as session:
            return await self._read(session, owner_id, workflow_id)

    async def reserve_reply(self, owner_id: str, reply: ReplyReservation) -> bool:
        """Pin the ID at ingress while allowing a retry against the same prompt."""
        async with self._transaction() as session:
            await self._reply_workflow(session, owner_id, reply)
            await session.execute(
                insert(TaskReplyRow)
                .values(
                    owner_id=owner_id,
                    task_id=reply.task_id,
                    reply_id=reply.reply_id,
                    prompt_id=reply.binding.prompt_id,
                )
                .on_conflict_do_nothing()
            )
            row = await session.get(TaskReplyRow, (owner_id, reply.task_id, reply.reply_id))
            return row is not None and row.prompt_id == reply.binding.prompt_id

    async def claim_reply(
        self, owner_id: str, reply: ReplyReservation, submission: SubmitAnswers
    ) -> Workflow:
        """Consume the reservation and claim execution in one transaction."""
        async with self._transaction() as session:
            current = await self._reply_workflow(session, owner_id, reply)
            consumed = await session.scalar(
                update(TaskReplyRow)
                .where(
                    TaskReplyRow.owner_id == owner_id,
                    TaskReplyRow.task_id == reply.task_id,
                    TaskReplyRow.reply_id == reply.reply_id,
                    TaskReplyRow.prompt_id == reply.binding.prompt_id,
                )
                .values(prompt_id=None)
                .returning(TaskReplyRow.reply_id)
            )
            if consumed is None:
                raise WorkflowVersionConflict("The reply is no longer reserved for this prompt.")
            return await apply_workflow_event(session, current, ResumeAnalysis(submission))

    async def _reply_workflow(
        self, session: AsyncSession, owner_id: str, reply: ReplyReservation
    ) -> Workflow:
        expected = reply.binding
        # Match the cancellation/creation lock order: task before association and workflow.
        row = await session.scalar(
            select(TaskRow)
            .where(
                TaskRow.owner_id == owner_id,
                TaskRow.task_id == reply.task_id,
                TaskRow.context_id == expected.context_id,
            )
            .with_for_update()
        )
        if row is None or row.state != TaskState.TASK_STATE_INPUT_REQUIRED:
            raise WorkflowVersionConflict("The task is no longer waiting for a reply.")
        task = Task.FromString(row.payload)
        binding = await session.get(
            TaskWorkflowRow, (owner_id, reply.task_id), with_for_update=True
        )
        if (
            binding is None
            or not expected.prompt_id
            or task.status.message.message_id != expected.prompt_id
            or binding.prompt_id != expected.prompt_id
            or binding.prompt_version != expected.prompt_version
            or binding.workflow_id != expected.workflow_id
        ):
            raise WorkflowVersionConflict("The clarification prompt has changed.")
        workflow = await self._read(session, owner_id, binding.workflow_id)
        if (
            workflow.state is not WorkflowState.AWAITING_ANSWERS
            or workflow.version != expected.prompt_version
        ):
            raise WorkflowVersionConflict("The clarification round has changed.")
        return workflow

    async def update(
        self, owner_id: str, workflow_id: UUID, *, expected_version: int, event: WorkflowEvent
    ) -> Workflow:
        async with self._transaction() as session:
            current = await self._read(session, owner_id, workflow_id)
            if current.version != expected_version:
                raise WorkflowVersionConflict("The workflow version has changed.")
            return await apply_workflow_event(session, current, event)

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[AsyncSession]:
        try:
            async with self._sessions() as session, session.begin():
                yield session
        except (
            SQLAlchemyError,
            PostgresError,
            InterfaceError,
            OSError,
            ValidationError,
            PydanticSerializationError,
            UnicodeError,
        ):
            # Driver and validation errors can include bound values or server error detail.
            raise WorkflowPersistenceError("Workflow database operation failed.") from None

    @staticmethod
    async def _read(session: AsyncSession, owner_id: str, workflow_id: UUID) -> Workflow:
        row = await session.scalar(
            select(WorkflowRow).where(
                WorkflowRow.owner_id == owner_id, WorkflowRow.workflow_id == workflow_id
            )
        )
        if row is None:
            raise WorkflowNotFound("Workflow not found.")
        return workflow_from_row(row)


def _content(workflow: Workflow) -> _WorkflowContent:
    return _WorkflowContent(
        original_requirement=workflow.original_requirement,
        policy=workflow.policy,
        rounds=workflow.rounds,
        final_result=workflow.final_result,
        round_limit_reached=workflow.round_limit_reached,
        managed_context=workflow.managed_context,
        failure_category=workflow.failure_category,
    )


def workflow_from_row(row: WorkflowRow) -> Workflow:
    try:
        content = _WorkflowContent.model_validate(row.content)
        return Workflow(
            id=row.workflow_id,
            owner_id=row.owner_id,
            state=WorkflowState(row.state),
            version=row.version,
            original_requirement=content.original_requirement,
            policy=content.policy,
            rounds=content.rounds,
            final_result=content.final_result,
            round_limit_reached=content.round_limit_reached,
            managed_context=content.managed_context,
            failure_category=content.failure_category,
        )
    except ValueError:
        # Store reads and startup recovery share this boundary.
        raise WorkflowPersistenceError("Invalid persisted workflow snapshot.") from None


async def apply_workflow_event(
    session: AsyncSession, current: Workflow, event: WorkflowEvent
) -> Workflow:
    updated = current.apply(deepcopy(event))
    claim = await session.scalar(
        update(WorkflowRow)
        .where(
            WorkflowRow.owner_id == current.owner_id,
            WorkflowRow.workflow_id == current.id,
            WorkflowRow.version == current.version,
            WorkflowRow.state == current.state.value,
        )
        .values(
            state=updated.state.value,
            version=updated.version,
            updated_at=func.statement_timestamp(),
            content=_content(updated).model_dump(mode="json", warnings="error"),
        )
        .returning(WorkflowRow.workflow_id)
    )
    if claim is None:
        # READ COMMITTED rechecks the predicate after a concurrent writer commits.
        raise WorkflowVersionConflict("The workflow version has changed.")
    return updated
