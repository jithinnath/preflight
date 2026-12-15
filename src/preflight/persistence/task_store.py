import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from decimal import Decimal

from a2a.server.cluster.task_store import (
    ConcurrentTaskModificationError,
    StoredTask,
    VersionedTaskStore,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events import Event
from a2a.server.owner_resolver import OwnerResolver
from a2a.types import ListTasksRequest, ListTasksResponse, Task, TaskState
from a2a.utils.constants import DEFAULT_LIST_TASKS_PAGE_SIZE, TERMINAL_TASK_STATES
from a2a.utils.errors import InternalError, InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    decode_page_token,
    encode_list_tasks_cursor,
    validate_page_size,
)
from asyncpg.exceptions import InterfaceError, PostgresError  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from preflight.persistence.schema import TaskRow, TaskWorkflowRow, WorkflowRow, task_versions
from preflight.workflow.models import WorkflowState

_CREATION_RECEIPT = "preflight.task_creation_receipt"


class PostgresTaskStore(VersionedTaskStore):
    """The SDK's versioned snapshot interface, used by its local request handler."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *, owner_resolver: OwnerResolver
    ) -> None:
        self._sessions = sessions
        self._owner_resolver = owner_resolver

    @staticmethod
    def creation_receipt(context: ServerCallContext) -> asyncio.Event:
        # The SDK saves the submitted Task on its consumer, separately from execution.
        receipt = asyncio.Event()
        context.state[_CREATION_RECEIPT] = receipt
        return receipt

    def _owner(self, context: ServerCallContext) -> str:
        owner = self._owner_resolver(context)
        if not owner.strip():
            raise InternalError(message="Authenticated task owner is unavailable.")
        return owner

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[AsyncSession]:
        try:
            async with self._sessions.begin() as session:
                yield session
        except (SQLAlchemyError, PostgresError, InterfaceError, OSError, UnicodeError):
            raise InternalError(message="Task database operation failed.") from None

    async def save(
        self,
        task: Task,
        *,
        event: Event | None,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        owner = self._owner(context)
        cancel = task.status.state == TaskState.TASK_STATE_CANCELED
        snapshot = task
        async with self._transaction() as session:
            if prev_version.is_missing and not cancel:
                version = await session.scalar(
                    insert(TaskRow)
                    .values(
                        task_id=task.id,
                        owner_id=owner,
                        context_id=task.context_id,
                        version=task_versions.next_value(),
                        state=task.status.state,
                        status_ns=_status_ns(task),
                        payload=task.SerializeToString(),
                    )
                    .on_conflict_do_nothing(index_elements=[TaskRow.task_id])
                    .returning(TaskRow.version)
                )
                if version is None:
                    raise ConcurrentTaskModificationError(task.id)
            else:
                row = await lock_task(session, task.id, owner)
                if (
                    row is None
                    or row.context_id != task.context_id
                    or row.state in TERMINAL_TASK_STATES
                ):
                    raise ConcurrentTaskModificationError(task.id)

                if prev_version != TaskVersion(row.version):
                    if not cancel:
                        raise ConcurrentTaskModificationError(task.id)
                    # SDK cancellation can win against a newer live snapshot. Retain
                    # its history, metadata and artifacts instead of restoring stale data.
                    snapshot = Task.FromString(row.payload)
                    if snapshot.status.HasField("message"):
                        snapshot.history.append(snapshot.status.message)
                    snapshot.status.state = TaskState.TASK_STATE_CANCELED
                    snapshot.status.ClearField("message")
                if cancel:
                    await self._cancel_workflow(session, owner, task.id)
                version = await write_task_snapshot(session, row, snapshot)

        if snapshot is not task:
            task.CopyFrom(snapshot)
        if prev_version.is_missing and not cancel:
            receipt = context.state.pop(_CREATION_RECEIPT, None)
            if isinstance(receipt, asyncio.Event):
                receipt.set()
        return TaskVersion(version)

    async def get(self, task_id: str, context: ServerCallContext) -> StoredTask | None:
        owner = self._owner(context)
        async with self._transaction() as session:
            row = await session.scalar(
                select(TaskRow).where(TaskRow.task_id == task_id, TaskRow.owner_id == owner)
            )
            if row is None:
                return None
            return StoredTask(Task.FromString(row.payload), TaskVersion(row.version))

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        owner = self._owner(context)
        async with self._transaction() as session:
            row = await lock_task(session, task_id, owner)
            if row is not None:
                await self._cancel_workflow(session, owner, task_id)
                await session.execute(
                    delete(TaskRow).where(TaskRow.task_id == task_id, TaskRow.owner_id == owner)
                )

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        owner = self._owner(context)
        if params.HasField("page_size"):
            validate_page_size(params.page_size)
        page_size = params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE
        query = select(TaskRow).where(TaskRow.owner_id == owner)
        if params.context_id:
            query = query.where(TaskRow.context_id == params.context_id)
        if params.status:
            query = query.where(TaskRow.state == params.status)
        if params.HasField("status_timestamp_after"):
            query = query.where(
                TaskRow.status_ns >= Decimal(params.status_timestamp_after.ToNanoseconds())
            )

        async with self._transaction() as session:
            total = await session.scalar(select(func.count()).select_from(query.subquery()))
            if params.page_token:
                cursor = decode_list_tasks_cursor(params.page_token)
                inclusive = cursor is None
                if cursor is None:
                    start = await session.scalar(
                        select(TaskRow).where(
                            TaskRow.owner_id == owner,
                            TaskRow.task_id == decode_page_token(params.page_token),
                        )
                    )
                    if start is None:
                        raise InvalidParamsError(message="Invalid page token.")
                    cursor = _cursor(start)
                query = query.where(_after_cursor(cursor, inclusive=inclusive))
            rows = (
                await session.scalars(
                    query.order_by(
                        TaskRow.status_ns.desc().nulls_last(), TaskRow.task_id.desc()
                    ).limit(page_size + 1)
                )
            ).all()

        page = rows[:page_size]
        return ListTasksResponse(
            tasks=[Task.FromString(row.payload) for row in page],
            total_size=total,
            page_size=page_size,
            next_page_token=encode_list_tasks_cursor(_cursor(page[-1]))
            if len(rows) > page_size
            else "",
        )

    @staticmethod
    async def _cancel_workflow(session: AsyncSession, owner: str, task_id: str) -> None:
        workflow_id = (
            select(TaskWorkflowRow.workflow_id)
            .where(TaskWorkflowRow.owner_id == owner, TaskWorkflowRow.task_id == task_id)
            .scalar_subquery()
        )
        # Cancellation changes no content. The same state/version predicates used
        # by workflow claims force a concurrent resume or completion to recheck.
        await session.execute(
            update(WorkflowRow)
            .where(
                WorkflowRow.owner_id == owner,
                WorkflowRow.workflow_id == workflow_id,
                WorkflowRow.state.in_(
                    (WorkflowState.READY, WorkflowState.RUNNING, WorkflowState.AWAITING_ANSWERS)
                ),
            )
            .values(
                state=WorkflowState.CANCELLED,
                version=WorkflowRow.version + 1,
                updated_at=func.statement_timestamp(),
            )
        )


async def lock_task(session: AsyncSession, task_id: str, owner: str) -> TaskRow | None:
    return await session.scalar(
        select(TaskRow)
        .where(TaskRow.task_id == task_id, TaskRow.owner_id == owner)
        .with_for_update()
    )


async def write_task_snapshot(session: AsyncSession, row: TaskRow, task: Task) -> int:
    if task.id != row.task_id or task.context_id != row.context_id:
        raise ConcurrentTaskModificationError(task.id)
    version = await session.scalar(
        update(TaskRow)
        .where(
            TaskRow.task_id == row.task_id,
            TaskRow.owner_id == row.owner_id,
            TaskRow.version == row.version,
        )
        .values(
            version=task_versions.next_value(),
            state=task.status.state,
            status_ns=_status_ns(task),
            payload=task.SerializeToString(),
        )
        .returning(TaskRow.version)
    )
    if version is None:
        raise ConcurrentTaskModificationError(task.id)
    return version


def _status_ns(task: Task) -> Decimal | None:
    if task.status.HasField("timestamp"):
        return Decimal(task.status.timestamp.ToNanoseconds())
    return None


def _cursor(row: TaskRow) -> ListTasksCursor:
    return ListTasksCursor(int(row.status_ns) if row.status_ns is not None else None, row.task_id)


def _after_cursor(cursor: ListTasksCursor, *, inclusive: bool) -> ColumnElement[bool]:
    id_after = TaskRow.task_id <= cursor.task_id if inclusive else TaskRow.task_id < cursor.task_id
    if cursor.timestamp_ns is None:
        return and_(TaskRow.status_ns.is_(None), id_after)
    if not -62_135_596_800_000_000_000 <= cursor.timestamp_ns <= 253_402_300_799_999_999_999:
        raise InvalidParamsError(message="Invalid page token.")
    timestamp = Decimal(cursor.timestamp_ns)
    return or_(
        TaskRow.status_ns < timestamp,
        and_(TaskRow.status_ns == timestamp, id_after),
        TaskRow.status_ns.is_(None),
    )
