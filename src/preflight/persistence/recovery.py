import logging
from uuid import uuid4

from a2a.types import Artifact, Message, Part, Role, Task, TaskState, TaskStatus
from a2a.utils.constants import TERMINAL_TASK_STATES
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from preflight.a2a.presentation import (
    ANALYSIS_ARTIFACT_NAME,
    OutputProfile,
    analysis_artifact,
    analysis_failure_part,
    clarification_part,
    completion_part,
)
from preflight.diagnostics import event, identifier
from preflight.persistence.schema import TaskRow, TaskWorkflowRow, WorkflowRow
from preflight.persistence.task_store import lock_task, write_task_snapshot
from preflight.persistence.workflow_store import apply_workflow_event, workflow_from_row
from preflight.workflow.models import AnalysisInterrupted, Workflow, WorkflowState

_INTERRUPTED_STATES = (WorkflowState.READY, WorkflowState.RUNNING)
_PROJECTED_STATES = {
    WorkflowState.FAILED: TaskState.TASK_STATE_FAILED,
    WorkflowState.COMPLETED: TaskState.TASK_STATE_COMPLETED,
    WorkflowState.CANCELLED: TaskState.TASK_STATE_CANCELED,
    WorkflowState.AWAITING_ANSWERS: TaskState.TASK_STATE_INPUT_REQUIRED,
}
_RETRY_ANALYSIS = "Analysis was interrupted. Submit a new task to retry."
_RETRY_SUBMISSION = "Submission was interrupted. Submit a new task to retry."


async def reconcile(sessions: async_sessionmaker[AsyncSession], profile: OutputProfile) -> None:
    """Repair persisted tasks before the sole application worker starts serving."""
    async with sessions() as session:
        linked_task = (
            select(TaskWorkflowRow.task_id)
            .where(
                TaskWorkflowRow.owner_id == TaskRow.owner_id,
                TaskWorkflowRow.task_id == TaskRow.task_id,
            )
            .exists()
        )
        tasks = (
            await session.execute(
                select(TaskRow.owner_id, TaskRow.task_id)
                .where(or_(linked_task, TaskRow.state == TaskState.TASK_STATE_SUBMITTED))
                .order_by(TaskRow.task_id)
            )
        ).all()
        linked_workflow = (
            select(TaskWorkflowRow.workflow_id)
            .where(
                TaskWorkflowRow.owner_id == WorkflowRow.owner_id,
                TaskWorkflowRow.workflow_id == WorkflowRow.workflow_id,
            )
            .exists()
        )
        workflows = (
            await session.execute(
                select(WorkflowRow.owner_id, WorkflowRow.workflow_id).where(
                    ~linked_workflow, WorkflowRow.state.in_(_INTERRUPTED_STATES)
                )
            )
        ).all()

    for owner_id, task_id in tasks:
        async with sessions.begin() as session:
            await _reconcile_task(session, owner_id, task_id, profile)

    for owner_id, workflow_id in workflows:
        async with sessions.begin() as session:
            row = await session.get(WorkflowRow, (owner_id, workflow_id), with_for_update=True)
            if row is not None and row.state in _INTERRUPTED_STATES:
                await apply_workflow_event(session, workflow_from_row(row), AnalysisInterrupted())


async def _reconcile_task(
    session: AsyncSession, owner_id: str, task_id: str, profile: OutputProfile
) -> None:
    row = await lock_task(session, task_id, owner_id)
    if row is None:
        return
    task = Task.FromString(row.payload)
    if (task.id, task.context_id, task.status.state) != (row.task_id, row.context_id, row.state):
        raise RuntimeError("The task snapshot does not match its indexed identity or state.")
    binding = await session.get(TaskWorkflowRow, (owner_id, task_id), with_for_update=True)
    if binding is None:
        if task.status.state == TaskState.TASK_STATE_SUBMITTED:
            _set_status(
                task,
                TaskState.TASK_STATE_FAILED,
                _agent_message(task, Part(text=_RETRY_SUBMISSION)),
            )
            await write_task_snapshot(session, row, task)
        return

    workflow_row = await session.get(
        WorkflowRow, (owner_id, binding.workflow_id), with_for_update=True
    )
    if workflow_row is None:
        raise RuntimeError("The task is missing its associated workflow.")
    workflow = workflow_from_row(workflow_row)
    interrupted = workflow.state in _INTERRUPTED_STATES
    target = TaskState.TASK_STATE_FAILED if interrupted else _PROJECTED_STATES[workflow.state]
    if task.status.state in TERMINAL_TASK_STATES and task.status.state != target:
        event(
            "recovery.state_conflict",
            level=logging.ERROR,
            task_id=identifier(task_id),
            workflow_id=identifier(str(workflow.id)),
            task_state=TaskState.Name(task.status.state),
            workflow_state=workflow.state.value,
        )
        if target not in TERMINAL_TASK_STATES or interrupted:
            raise RuntimeError("A terminal task conflicts with an unfinished workflow.")
        # Both records are terminal. Keep the protocol history and domain outcome intact.
        return
    if interrupted:
        workflow = await apply_workflow_event(session, workflow, AnalysisInterrupted())

    if target == TaskState.TASK_STATE_INPUT_REQUIRED:
        if binding.prompt_version != workflow.version or not binding.prompt_id:
            binding.prompt_id = str(uuid4())
            binding.prompt_version = workflow.version
            binding.prompt_retry = False
        if target == task.status.state and task.status.message.message_id == binding.prompt_id:
            return
        prompt = next(
            (
                message
                for message in task.history
                if message.role == Role.ROLE_AGENT and message.message_id == binding.prompt_id
            ),
            None,
        )
        if prompt is None:
            prompt = _agent_message(
                task,
                clarification_part(workflow, retry=binding.prompt_retry),
                message_id=binding.prompt_id,
            )
        _set_status(task, target, prompt)
    elif task.status.state == target:
        return
    elif target == TaskState.TASK_STATE_COMPLETED:
        if profile.publishes_json_artifact:
            _restore_artifact(task, workflow)
        _set_status(task, target, _agent_message(task, completion_part(workflow)))
    elif target == TaskState.TASK_STATE_FAILED:
        part = Part(text=_RETRY_ANALYSIS) if interrupted else analysis_failure_part(workflow)
        _set_status(task, target, _agent_message(task, part))
    else:
        _set_status(task, target)
    await write_task_snapshot(session, row, task)


def _agent_message(task: Task, part: Part, *, message_id: str | None = None) -> Message:
    return Message(
        message_id=message_id or str(uuid4()),
        role=Role.ROLE_AGENT,
        task_id=task.id,
        context_id=task.context_id,
        parts=[part],
    )


def _set_status(task: Task, state: TaskState, message: Message | None = None) -> None:
    # The SDK moves the previous status message into the task history.
    previous = task.status.message
    if task.status.HasField("message") and not any(
        entry.message_id == previous.message_id for entry in task.history
    ):
        task.history.append(previous)
    status = TaskStatus(state=state)
    if message is not None:
        status.message.CopyFrom(message)
        for index in reversed(range(len(task.history))):
            if task.history[index].message_id == message.message_id:
                del task.history[index]
    status.timestamp.GetCurrentTime()
    task.status.CopyFrom(status)


def _restore_artifact(task: Task, workflow: Workflow) -> None:
    parts, metadata = analysis_artifact(workflow)
    existing = next(
        (value for value in task.artifacts if value.name == ANALYSIS_ARTIFACT_NAME), None
    )
    if existing is None:
        task.artifacts.append(
            Artifact(
                artifact_id=str(uuid4()),
                name=ANALYSIS_ARTIFACT_NAME,
                parts=parts,
                metadata=metadata,
            )
        )
    else:
        del existing.parts[:]
        existing.parts.extend(parts)
        if "round_limit_reached" in existing.metadata and "round_limit_reached" not in metadata:
            del existing.metadata["round_limit_reached"]
        existing.metadata.update(metadata)
