import asyncio
from uuid import uuid4

import pytest
from a2a.helpers.proto_helpers import new_data_part
from a2a.server.cluster.task_store import ConcurrentTaskModificationError
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.types import Artifact, ListTasksRequest, Message, Part, Role, Task, TaskState, TaskStatus
from a2a.utils.errors import InternalError, InvalidParamsError
from a2a.utils.task import encode_page_token
from google.protobuf.timestamp_pb2 import Timestamp
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from preflight.a2a.auth import authenticated_task_owner
from preflight.persistence import (
    PostgresWorkflowStore,
    create_database_engine,
    create_session_factory,
)
from preflight.persistence.schema import TaskWorkflowRow, WorkflowRow
from preflight.persistence.task_store import PostgresTaskStore
from preflight.workflow.models import WorkflowState
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import TaskIdentity, WorkflowVersionConflict

pytestmark = pytest.mark.anyio


def caller(owner):
    return ServerCallContext(tenant="untrusted", state={"preflight.authenticated_owner": owner})


@pytest.fixture
def owners():
    return caller(uuid4().hex), caller(uuid4().hex)


@pytest.fixture
def tasks(engine):
    return PostgresTaskStore(
        create_session_factory(engine), owner_resolver=authenticated_task_owner
    )


def task_for(task_id, *, context="context", state=TaskState.TASK_STATE_WORKING, timestamp=None):
    return Task(id=task_id, context_id=context, status=TaskStatus(state=state, timestamp=timestamp))


async def put(tasks, task, context, version=TaskVersion.MISSING):
    return await tasks.save(task, event=None, prev=None, prev_version=version, context=context)


async def test_full_protobuf_snapshot_survives_engine_recreation(postgres_url, owners):
    owner, _ = owners
    message = Message(
        message_id="message-1",
        role=Role.ROLE_AGENT,
        task_id="complete-task",
        context_id="context",
        reference_task_ids=["reference"],
        extensions=["https://example.test/extension"],
        parts=[
            Part(text="Café", media_type="text/markdown"),
            Part(raw=b"\x00\x01", media_type="application/octet-stream"),
            Part(url="https://example.test/file"),
            new_data_part({"nested": [None, {"enabled": True, "count": 4.5}]}),
        ],
    )
    message.metadata.update({"message": {"a": [1, "two"]}})
    message.parts[0].metadata.update({"part": True})
    task = task_for(
        "complete-task",
        state=TaskState.TASK_STATE_COMPLETED,
        timestamp=Timestamp(seconds=253402300799, nanos=999999999),
    )
    task.status.message.CopyFrom(message)
    task.history.append(message)
    task.artifacts.append(
        Artifact(
            artifact_id="artifact-1",
            name="analysis",
            description="Full artifact",
            parts=message.parts,
            extensions=message.extensions,
            metadata=message.metadata,
        )
    )
    task.metadata.update({"artifact": {"provisional": False}, "tenant": "client-value"})
    first = create_database_engine(postgres_url)
    try:
        store = PostgresTaskStore(
            create_session_factory(first), owner_resolver=authenticated_task_owner
        )
        version = await put(store, task, owner)
    finally:
        await first.dispose()

    recreated = create_database_engine(postgres_url)
    try:
        store = PostgresTaskStore(
            create_session_factory(recreated), owner_resolver=authenticated_task_owner
        )
        stored = await store.get(task.id, owner)
        assert stored is not None
        assert stored.task == task
        assert stored.version == version
        stored.task.history.clear()
        reloaded = await store.get(task.id, owner)
        assert reloaded is not None and reloaded.task == task
        page = await store.list(
            ListTasksRequest(status_timestamp_after=task.status.timestamp), owner
        )
        assert list(page.tasks) == [task]
    finally:
        await recreated.dispose()


async def test_every_operation_is_owner_scoped_and_fails_closed(tasks, owners):
    owner, other = owners
    snapshot = task_for("private-task")
    version = await put(tasks, snapshot, owner)
    assert await tasks.get(snapshot.id, other) is None
    assert (
        await tasks.list(ListTasksRequest(context_id=snapshot.context_id), other)
    ).total_size == 0
    await tasks.delete(snapshot.id, other)

    for seen in (TaskVersion.MISSING, version):
        with pytest.raises(ConcurrentTaskModificationError):
            await put(tasks, snapshot, other, seen)
    with pytest.raises(ConcurrentTaskModificationError):
        await put(tasks, task_for(snapshot.id, context="different"), owner, version)
    canceled = task_for(snapshot.id, state=TaskState.TASK_STATE_CANCELED)
    with pytest.raises(ConcurrentTaskModificationError):
        await put(tasks, canceled, other, version)
    assert (await tasks.get(snapshot.id, owner)).task == snapshot

    # The SDK can populate tenant from request data. The resolver ignores that field.
    unauthenticated = ServerCallContext(tenant=authenticated_task_owner(owner))
    for operation in (
        lambda: tasks.get(snapshot.id, unauthenticated),
        lambda: tasks.delete(snapshot.id, unauthenticated),
        lambda: tasks.list(ListTasksRequest(), unauthenticated),
        lambda: put(tasks, snapshot, unauthenticated),
    ):
        with pytest.raises(InternalError, match="Authenticated task owner is unavailable"):
            await operation()

    await tasks.delete(snapshot.id, owner)
    assert await tasks.get(snapshot.id, owner) is None
    replacement = await put(tasks, snapshot, owner)
    assert replacement.is_after(version)
    with pytest.raises(ConcurrentTaskModificationError):
        await put(tasks, snapshot, owner, version)


async def test_concurrent_initial_claims_and_stale_writes(tasks, owners):
    snapshot = task_for("contended-task")

    async def attempt(task, owner, version=TaskVersion.MISSING):
        try:
            return await put(tasks, task, owner, version)
        except ConcurrentTaskModificationError:
            return None

    first, second = await asyncio.gather(*(attempt(snapshot, owner) for owner in owners))
    assert (first is None) != (second is None)
    owner, other = owners if first is not None else tuple(reversed(owners))
    version = first or second
    assert version is not None
    assert await tasks.get(snapshot.id, other) is None

    replies = [task_for(snapshot.id) for _ in range(2)]
    for index, reply in enumerate(replies):
        reply.metadata.update({"writer": index})
    updates = await asyncio.gather(*(attempt(reply, owner, version) for reply in replies))
    [(winner, latest_version)] = [
        (reply, written) for reply, written in zip(replies, updates, strict=True) if written
    ]
    assert latest_version.is_after(version)
    assert (await tasks.get(snapshot.id, owner)).task == winner

    cancel = task_for(snapshot.id, state=TaskState.TASK_STATE_CANCELED)
    await put(tasks, cancel, owner, version)
    assert (await tasks.get(snapshot.id, owner)).task.metadata == winner.metadata
    assert (await tasks.get(snapshot.id, owner)).task.status.state == TaskState.TASK_STATE_CANCELED
    assert await attempt(winner, owner, latest_version) is None


async def test_filters_and_cursor_pagination(tasks, owners):
    owner, other = owners
    older = Timestamp(seconds=100, nanos=1)
    newer = Timestamp(seconds=100, nanos=2)
    prefix = uuid4().hex
    ids = [f"{prefix}-{suffix}" for suffix in "abcde"]
    snapshots = [
        task_for(ids[0]),
        task_for(ids[1], timestamp=older),
        task_for(ids[2], timestamp=older),
        task_for(ids[3], timestamp=newer, state=TaskState.TASK_STATE_INPUT_REQUIRED),
        task_for(ids[4], context="another", timestamp=newer),
    ]
    for task in snapshots:
        await put(tasks, task, owner)
    foreign = task_for(f"{prefix}-foreign", timestamp=newer)
    await put(tasks, foreign, other)

    first = await tasks.list(ListTasksRequest(context_id="context", page_size=2), owner)
    assert (first.page_size, first.total_size) == (2, 4)
    assert [task.id for task in first.tasks] == [ids[3], ids[2]]
    # The position survives deletion of the last task on the preceding page.
    await tasks.delete(ids[2], owner)
    second = await tasks.list(
        ListTasksRequest(context_id="context", page_size=2, page_token=first.next_page_token),
        owner,
    )
    assert second.total_size == 3 and not second.next_page_token
    assert [task.id for task in second.tasks] == [ids[1], ids[0]]

    filtered = await tasks.list(
        ListTasksRequest(
            context_id="context",
            status=TaskState.TASK_STATE_INPUT_REQUIRED,
            status_timestamp_after=newer,
        ),
        owner,
    )
    assert list(filtered.tasks) == [snapshots[3]]
    across_contexts = await tasks.list(ListTasksRequest(status_timestamp_after=newer), owner)
    assert [task.id for task in across_contexts.tasks] == [ids[4], ids[3]]
    legacy = await tasks.list(ListTasksRequest(page_token=encode_page_token(ids[1])), owner)
    assert [task.id for task in legacy.tasks] == [ids[1], ids[0]]
    for token in (encode_page_token(foreign.id), "invalid!"):
        with pytest.raises(InvalidParamsError):
            await tasks.list(ListTasksRequest(page_token=token), owner)


async def test_association_constraints_and_cancel_transaction(
    engine, tasks, owners, managed_context_for
):
    owner, _ = owners
    owner_id, other_id = map(authenticated_task_owner, owners)
    sessions = create_session_factory(engine)
    workflows = PostgresWorkflowStore(sessions)
    policy = ClarificationPolicy()
    snapshot = task_for("associated", state=TaskState.TASK_STATE_SUBMITTED)
    version = await put(tasks, snapshot, owner)
    identity = TaskIdentity(snapshot.id, snapshot.context_id)
    context = managed_context_for(owner_id)
    for wrong_owner, wrong_identity in (
        (other_id, identity),
        (owner_id, TaskIdentity(snapshot.id, "wrong context")),
        (owner_id, TaskIdentity("missing", snapshot.context_id)),
    ):
        with pytest.raises(WorkflowVersionConflict):
            await workflows.create(wrong_owner, "Plan", policy=policy, task=wrong_identity)

    async def bind():
        try:
            return await workflows.create(
                owner_id, "Plan", policy=policy, task=identity, managed_context=context
            )
        except WorkflowVersionConflict:
            return None

    bindings = await asyncio.gather(bind(), bind())
    (workflow,) = [bound for bound in bindings if bound is not None]
    binding = await workflows.find_task(owner_id, snapshot.id)
    assert binding is not None
    assert (binding.context_id, binding.workflow_id) == (snapshot.context_id, workflow.id)
    assert await workflows.find_task(other_id, snapshot.id) is None
    assert not await workflows.record_reply(other_id, snapshot.id, "reply")
    reply_results = await asyncio.gather(
        *(workflows.record_reply(owner_id, snapshot.id, "reply") for _ in range(2))
    )
    assert sorted(reply_results) == [False, True]
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(WorkflowRow)
                .where(WorkflowRow.owner_id == owner_id)
            )
            == 1
        )

    foreign_workflow = await workflows.create(other_id, "Foreign", policy=policy)
    other_task = task_for("unbound", state=TaskState.TASK_STATE_SUBMITTED)
    await put(tasks, other_task, owner)
    # Even direct writes must honor both scoped foreign keys and the unique workflow binding.
    for owner_key, workflow_id, context_id in (
        (owner_id, foreign_workflow.id, other_task.context_id),
        (other_id, foreign_workflow.id, other_task.context_id),
        (owner_id, workflow.id, other_task.context_id),
        (owner_id, workflow.id, "wrong context"),
    ):
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                session.add(
                    TaskWorkflowRow(
                        owner_id=owner_key,
                        task_id=other_task.id,
                        context_id=context_id,
                        workflow_id=workflow_id,
                        prompt_id="",
                        prompt_version=0,
                    )
                )

    canceled = task_for(snapshot.id, state=TaskState.TASK_STATE_CANCELED)
    await put(tasks, canceled, owner, version)
    cancelled = await workflows.get(owner_id, workflow.id)
    assert cancelled.state is WorkflowState.CANCELLED
    assert cancelled.managed_context == context
    await tasks.delete(snapshot.id, owner)
    assert await workflows.find_task(owner_id, snapshot.id) is None
    assert not await workflows.record_reply(owner_id, snapshot.id, "reply")
