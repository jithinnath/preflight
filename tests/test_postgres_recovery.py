import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.types import Artifact, Message, Part, Role, Task, TaskState, TaskStatus
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from preflight.a2a.auth import authenticated_task_owner
from preflight.a2a.presentation import OutputProfile, analysis_artifact, completion_part
from preflight.a2a.server import create_app
from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.mcp.github import GitHubRepository
from preflight.models import AnalysisFailure, AnalysisResult, RequirementAnalysis
from preflight.persistence import (
    PostgresWorkflowStore,
    create_session_factory,
    recovery,
    workflow_store,
)
from preflight.persistence.schema import TaskReplyRow
from preflight.persistence.task_store import PostgresTaskStore
from preflight.workflow.models import (
    AnalysisCancelled,
    AnalysisFailed,
    AnalysisFinished,
    ClarificationAnswer,
    InvalidWorkflowTransition,
    StartAnalysis,
    SubmitAnswers,
    WorkflowState,
)
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import TaskIdentity, WorkflowVersionConflict

pytestmark = pytest.mark.anyio
URL = "http://127.0.0.1:9999/"


def caller(owner):
    return ServerCallContext(state={"preflight.authenticated_owner": owner})


@pytest.fixture
def stores(engine):
    sessions = create_session_factory(engine)
    return (
        sessions,
        PostgresTaskStore(sessions, owner_resolver=authenticated_task_owner),
        PostgresWorkflowStore(sessions),
    )


@pytest.fixture
def result(analysis_payload):
    return AnalysisResult(
        analysis=RequirementAnalysis.model_validate(analysis_payload),
        investigation_status=AgentStatus.COMPLETED,
        investigation_iterations=1,
        repository_evidence_status=RepositoryEvidenceStatus.AVAILABLE,
    )


async def save(tasks, task, owner, version=TaskVersion.MISSING):
    return await tasks.save(
        task, event=None, prev=None, prev_version=version, context=caller(owner)
    )


async def seed(stores, owner, *, policy=None, prefix="recovery", managed_context=None):
    _, tasks, workflows = stores
    task = Task(
        id=f"{prefix}-{uuid4().hex}",
        context_id=uuid4().hex,
        metadata={"client": "kept"},
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[Message(message_id="initial", role=Role.ROLE_USER, parts=[Part(text="Plan")])],
    )
    version = await save(tasks, task, owner)
    workflow = await workflows.create(
        owner,
        "Plan",
        policy=policy or ClarificationPolicy(),
        task=TaskIdentity(task.id, task.context_id),
        managed_context=managed_context,
    )
    return task, version, workflow


async def apply(workflows, workflow, event):
    return await workflows.update(
        workflow.owner_id, workflow.id, expected_version=workflow.version, event=event
    )


def app_for(postgres_url, profile=OutputProfile.STANDARD):
    return create_app(
        GitHubRepository.parse("owner/repo"),
        advertised_url=URL,
        persistence="postgres",
        database_url=postgres_url,
        output_profile=profile,
    )


@pytest.mark.parametrize(
    ("profile", "partial_artifact"),
    [(OutputProfile.JIRA, False), (OutputProfile.STANDARD, False), (OutputProfile.STANDARD, True)],
)
async def test_startup_rebuilds_completion_without_runtime(
    postgres_url, stores, result, monkeypatch, profile, partial_artifact
):
    _, tasks, workflows = stores
    model = Mock(side_effect=AssertionError("startup invoked LLM"))
    mcp = Mock(side_effect=AssertionError("startup invoked MCP"))
    analyze = AsyncMock(side_effect=AssertionError("startup invoked analysis"))
    monkeypatch.setattr("preflight.runtime.LLMClient", model)
    monkeypatch.setattr("preflight.runtime.connect_github_tools", mcp)
    monkeypatch.setattr("preflight.a2a.server.analyze_requirement", analyze)

    task, version, workflow = await seed(stores, "local", policy=ClarificationPolicy(max_rounds=0))
    running = await apply(workflows, workflow, StartAnalysis())
    completed = await apply(workflows, running, AnalysisFinished(result))
    previous = Message(message_id="previous", role=Role.ROLE_AGENT, parts=[Part(text="Working")])
    task.status.CopyFrom(TaskStatus(state=TaskState.TASK_STATE_WORKING, message=previous))
    task.artifacts.append(Artifact(artifact_id="unrelated", name="Other"))
    if partial_artifact:
        parts, metadata = analysis_artifact(completed)
        task.artifacts.append(
            Artifact(
                artifact_id="persisted", name="requirement-analysis", parts=parts, metadata=metadata
            )
        )
    stale_version = await save(tasks, task, "local", version)

    first = app_for(postgres_url, profile)
    async with (
        first.router.lifespan_context(first),
        AsyncClient(transport=ASGITransport(app=first), base_url=URL) as client,
    ):
        response = await client.post(
            "/",
            headers={"A2A-Version": "1.0"},
            json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": task.id}},
        )
        assert response.json()["result"]["status"]["state"] == "TASK_STATE_COMPLETED"

    repaired = await tasks.get(task.id, caller("local"))
    assert repaired.version != stale_version
    snapshot = repaired.task
    assert (snapshot.id, snapshot.context_id) == (task.id, task.context_id)
    assert snapshot.metadata == task.metadata
    assert [item.message_id for item in snapshot.history] == ["initial", "previous"]
    assert snapshot.status.message.parts == [completion_part(completed)]
    assert snapshot.status.message.task_id == task.id
    assert snapshot.status.message.context_id == task.context_id
    assert snapshot.status.HasField("timestamp")
    assert snapshot.artifacts[0] == task.artifacts[0]
    if profile is OutputProfile.JIRA:
        assert len(snapshot.artifacts) == 1
    else:
        (artifact,) = snapshot.artifacts[1:]
        parts, _ = analysis_artifact(completed)
        assert artifact.parts == parts
        assert artifact.metadata["provisional"] is True
        assert artifact.metadata["round_limit_reached"] is True
        if partial_artifact:
            assert artifact.artifact_id == "persisted"
    binding = await workflows.find_task("local", task.id)
    assert binding.workflow_id == workflow.id
    assert await workflows.get("local", workflow.id) == completed
    assert await tasks.get(task.id, caller("other-tenant")) is None
    assert await workflows.find_task("other-tenant", task.id) is None
    second = app_for(postgres_url, profile)
    async with second.router.lifespan_context(second):
        assert await tasks.get(task.id, caller("local")) == repaired
    model.assert_not_called()
    mcp.assert_not_called()
    analyze.assert_not_awaited()


@pytest.mark.parametrize("prompt_case", ["missing", "bound", "retry", "history", "old_round"])
async def test_recovery_restores_current_prompt(stores, result, prompt_case):
    sessions, tasks, workflows = stores
    owner = uuid4().hex
    task, version, ready = await seed(stores, owner)
    waiting = await apply(
        workflows, await apply(workflows, ready, StartAnalysis()), AnalysisFinished(result)
    )
    prompt_id = "saved-prompt"
    if prompt_case != "missing":
        await workflows.record_prompt(
            owner,
            task.id,
            prompt_id,
            waiting.version - (prompt_case == "old_round"),
            retry=prompt_case == "retry",
        )
    if prompt_case == "history":
        task.history.append(
            Message(
                message_id=prompt_id,
                task_id=task.id,
                context_id=task.context_id,
                role=Role.ROLE_AGENT,
                parts=[Part(text="Saved retry prompt")],
            )
        )
    else:
        task.status.message.CopyFrom(Message(message_id="older", role=Role.ROLE_AGENT))
    await save(tasks, task, owner, version)
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    snapshot = await tasks.get(task.id, caller(owner))
    binding = await workflows.find_task(owner, task.id)
    assert binding.prompt_version == waiting.version
    assert snapshot.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    prompt = snapshot.task.status.message
    assert prompt.message_id == binding.prompt_id
    assert (prompt.task_id, prompt.context_id) == (task.id, task.context_id)
    if prompt_case in ("bound", "retry", "history"):
        assert prompt.message_id == prompt_id
    else:
        assert prompt.message_id != prompt_id
    if prompt_case == "history":
        assert prompt.parts[0].text == "Saved retry prompt"
    else:
        assert "reset-link-expiry" in prompt.parts[0].text
        assert ("could not be matched" in prompt.parts[0].text) == (prompt_case == "retry")
    assert prompt.message_id not in {entry.message_id for entry in snapshot.task.history}
    assert await workflows.get(owner, ready.id) == waiting
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    assert await tasks.get(task.id, caller(owner)) == snapshot


@pytest.mark.parametrize(
    "scenario", ["failed", "provider_failure", "cancelled", "ready", "running", "submission"]
)
async def test_recovery_projects_failure_and_cancellation(stores, scenario):
    sessions, tasks, workflows = stores
    owner = uuid4().hex
    if scenario == "submission":
        task = Task(
            id=uuid4().hex,
            context_id=uuid4().hex,
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )
        await save(tasks, task, owner)
        workflow = None
    else:
        task, _, workflow = await seed(stores, owner)
        if scenario != "ready":
            workflow = await apply(workflows, workflow, StartAnalysis())
        changes = {
            "failed": AnalysisFailed(),
            "provider_failure": AnalysisFailed(AnalysisFailure.AUTHENTICATION),
            "cancelled": AnalysisCancelled(),
        }
        if (change := changes.get(scenario)) is not None:
            workflow = await apply(workflows, workflow, change)
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    repaired = await tasks.get(task.id, caller(owner))
    if scenario == "cancelled":
        assert repaired.task.status.state == TaskState.TASK_STATE_CANCELED
        assert not repaired.task.status.HasField("message")
    else:
        assert repaired.task.status.state == TaskState.TASK_STATE_FAILED
        text = repaired.task.status.message.parts[0].text
        if scenario == "failed":
            assert text == "Requirement analysis failed."
        elif scenario == "provider_failure":
            assert "Ask the PreFlight operator to check the model credentials." in text
        else:
            assert "retry" in text
    if workflow is not None:
        saved = await workflows.get(owner, workflow.id)
        if scenario in ("ready", "running"):
            assert saved.state is WorkflowState.FAILED and saved.version == workflow.version + 1
        else:
            assert saved == workflow
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    assert await tasks.get(task.id, caller(owner)) == repaired


async def test_recovery_preserves_conflicting_terminal_snapshots(stores, result, caplog):
    sessions, tasks, workflows = stores
    owner = uuid4().hex
    task, version, ready = await seed(stores, owner, policy=ClarificationPolicy(max_rounds=0))
    final = await apply(
        workflows, await apply(workflows, ready, StartAnalysis()), AnalysisFinished(result)
    )
    task.status.state = TaskState.TASK_STATE_CANCELED
    terminal_version = await save(tasks, task, owner, version)
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    saved = await tasks.get(task.id, caller(owner))
    assert saved.task == task and saved.version == terminal_version
    assert await workflows.get(owner, ready.id) == final
    assert "recovery.state_conflict" in caplog.text
    assert task.id not in caplog.text


async def test_unfinished_workflow_conflict_blocks_startup(postgres_url, stores, result):
    _, tasks, workflows = stores
    owner = uuid4().hex
    task, version, ready = await seed(stores, owner)
    waiting = await apply(
        workflows, await apply(workflows, ready, StartAnalysis()), AnalysisFinished(result)
    )
    task.status.state = TaskState.TASK_STATE_FAILED
    failed_version = await save(tasks, task, owner, version)

    try:
        app = app_for(postgres_url)
        with pytest.raises(RuntimeError, match="startup reconciliation failed"):
            async with app.router.lifespan_context(app):
                pytest.fail("startup accepted requests with an unresolved workflow")
        assert await workflows.get(owner, ready.id) == waiting
        saved = await tasks.get(task.id, caller(owner))
        assert saved.version == failed_version and saved.task == task
    finally:
        await tasks.delete(task.id, caller(owner))


async def test_recovery_fails_unassociated_ready_and_running_workflows(stores):
    sessions, _, workflows = stores
    owner = uuid4().hex
    ready = await workflows.create(owner, "Plan", policy=ClarificationPolicy())
    other = await workflows.create(owner, "Other plan", policy=ClarificationPolicy())
    running = await apply(workflows, other, StartAnalysis())
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    for snapshot in (ready, running):
        saved = await workflows.get(owner, snapshot.id)
        assert saved.state is WorkflowState.FAILED
        assert saved.version == snapshot.version + 1


async def test_interrupted_reconciliation_rolls_back_pair_and_next_startup_retries(
    postgres_url, stores, monkeypatch
):
    _, tasks, workflows = stores
    first_owner, second_owner = uuid4().hex, uuid4().hex
    first, _, first_workflow = await seed(stores, first_owner, prefix="000")
    second, old_version, second_workflow = await seed(stores, second_owner, prefix="001")
    persist = recovery.write_task_snapshot

    async def interrupt_after_write(session, row, task):
        version = await persist(session, row, task)
        if task.id == second.id:
            raise RuntimeError("simulated crash")
        return version

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "write_task_snapshot", interrupt_after_write)
        app = app_for(postgres_url)
        with pytest.raises(RuntimeError, match="startup reconciliation failed"):
            async with app.router.lifespan_context(app):
                pytest.fail("startup accepted requests after reconciliation failed")
    first_repaired = await tasks.get(first.id, caller(first_owner))
    assert first_repaired.task.status.state == TaskState.TASK_STATE_FAILED
    assert (await workflows.get(first_owner, first_workflow.id)).state is WorkflowState.FAILED
    assert (await tasks.get(second.id, caller(second_owner))).version == old_version
    assert await workflows.get(second_owner, second_workflow.id) == second_workflow
    assert await tasks.get(first.id, caller(second_owner)) is None

    app = app_for(postgres_url)
    async with app.router.lifespan_context(app):
        assert await tasks.get(first.id, caller(first_owner)) == first_repaired
        assert (await tasks.get(second.id, caller(second_owner))).task.status.state == (
            TaskState.TASK_STATE_FAILED
        )
        assert (await workflows.get(second_owner, second_workflow.id)).state is WorkflowState.FAILED


async def test_reserved_reply_survives_rollback_and_restart(
    postgres_url, stores, result, monkeypatch, managed_context_for
):
    sessions, tasks, workflows = stores
    owner = uuid4().hex
    context = managed_context_for(owner)
    task, _, ready = await seed(stores, owner, managed_context=context)
    waiting = await apply(
        workflows, await apply(workflows, ready, StartAnalysis()), AnalysisFinished(result)
    )
    await recovery.reconcile(sessions, OutputProfile.STANDARD)
    binding = await workflows.find_task(owner, task.id)
    reply = workflow_store.ReplyReservation(task.id, binding, "reply")
    submission = SubmitAnswers(1, (ClarificationAnswer("reset-link-expiry", "15 minutes"),))
    with pytest.raises(WorkflowVersionConflict):
        await workflows.reserve_reply("foreign", reply)
    assert await workflows.reserve_reply(owner, reply)
    with pytest.raises(InvalidWorkflowTransition):
        await workflows.claim_reply(owner, reply, SubmitAnswers(2, submission.answers))
    write = workflow_store.apply_workflow_event

    async def fail_after_claim(session, current, event):
        await write(session, current, event)
        raise OperationalError("simulated database failure", None, Exception())

    with monkeypatch.context() as patch:
        patch.setattr(workflow_store, "apply_workflow_event", fail_after_claim)
        with pytest.raises(workflow_store.WorkflowPersistenceError):
            await workflows.claim_reply(owner, reply, submission)
    assert await workflows.get(owner, ready.id) == waiting
    async with sessions() as session:
        assert (
            await session.scalar(
                select(TaskReplyRow.prompt_id).where(
                    TaskReplyRow.owner_id == owner, TaskReplyRow.task_id == task.id
                )
            )
            == binding.prompt_id
        )

    app = app_for(postgres_url)
    async with app.router.lifespan_context(app):
        assert await workflows.reserve_reply(owner, reply)

        async def claim():
            try:
                return await workflows.claim_reply(owner, reply, submission)
            except WorkflowVersionConflict:
                return None

        (claimed,) = [
            value for value in await asyncio.gather(claim(), claim()) if value is not None
        ]
        assert claimed.state is WorkflowState.RUNNING
        assert claimed.rounds[-1].answers == submission.answers
        assert claimed.version == waiting.version + 1
        assert claimed.managed_context == context
        assert await workflows.get(owner, ready.id) == claimed

    app = app_for(postgres_url)
    async with app.router.lifespan_context(app):
        failed = await workflows.get(owner, ready.id)
        assert failed.state is WorkflowState.FAILED and failed.version == claimed.version + 1
        assert failed.managed_context == context
        snapshot = await tasks.get(task.id, caller(owner))
        assert "Submit a new task" in snapshot.task.status.message.parts[0].text
        assert [entry.message_id for entry in snapshot.task.history] == [
            "initial",
            binding.prompt_id,
        ]
        with pytest.raises(WorkflowVersionConflict):
            await workflows.claim_reply(owner, reply, submission)
