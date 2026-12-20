import asyncio
import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import AsyncAdaptedQueuePool

from preflight.a2a.presentation import OutputProfile
from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.models import AnalysisResult, RequirementAnalysis
from preflight.persistence import (
    PostgresWorkflowStore,
    WorkflowPersistenceError,
    create_database_engine,
    create_session_factory,
)
from preflight.persistence.recovery import reconcile
from preflight.persistence.schema import WorkflowRow
from preflight.workflow import WorkflowOrchestrator
from preflight.workflow.models import (
    AnalysisFinished,
    ClarificationAnswer,
    InvalidWorkflowTransition,
    ResumeAnalysis,
    StartAnalysis,
    SubmitAnswers,
    WorkflowState,
)
from preflight.workflow.orchestrator import ManagedAnalyzer
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import WorkflowNotFound, WorkflowVersionConflict

OWNER = "test-owner"
DESCRIPTION = "Plan password reset.\nInclude the café team."
POLICY = ClarificationPolicy(max_rounds=1)
SUBMISSION = SubmitAnswers(1, (ClarificationAnswer("reset-link-expiry", "15 minutes ⏱"),))
pytestmark = pytest.mark.anyio


@pytest.fixture
def store(engine):
    return PostgresWorkflowStore(create_session_factory(engine))


@pytest.fixture
def blocked(analysis_payload):
    payload = analysis_payload | {
        "clarification_questions": [
            *analysis_payload["clarification_questions"],
            {
                "id": "subject",
                "question": "What is the subject?",
                "blocking": False,
                "rationale": "Copy can change independently.",
                "suggested_default": "Password reset",
            },
        ],
    }
    return AnalysisResult(
        investigation_status=AgentStatus.COMPLETED,
        investigation_iterations=3,
        repository_evidence_status=RepositoryEvidenceStatus.AVAILABLE,
        analysis=RequirementAnalysis.model_validate(payload),
    )


async def park(store, blocked):
    workflow = await store.create(OWNER, DESCRIPTION, policy=POLICY)
    running = await store.update(OWNER, workflow.id, expected_version=0, event=StartAnalysis())
    return await store.update(
        OWNER, workflow.id, expected_version=running.version, event=AnalysisFinished(blocked)
    )


async def test_alembic_migrates_clean_database(engine):
    async with engine.connect() as connection:
        heads = await connection.run_sync(
            lambda conn: MigrationContext.configure(conn).get_current_heads()
        )
        assert heads == ("0006_onboarding_revision",)
        assert await connection.run_sync(
            lambda conn: inspect(conn).get_pk_constraint("workflows")["constrained_columns"]
        ) == ["owner_id", "workflow_id"]


@pytest.mark.parametrize("managed", [False, True])
async def test_round_trip_after_recreating_store_and_engine(
    postgres_url, blocked, caplog, managed, managed_context_for
):
    context = managed_context_for(OWNER) if managed else None
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    first_engine = create_database_engine(postgres_url)
    try:
        first = PostgresWorkflowStore(create_session_factory(first_engine))
        latest = blocked.model_copy(update={"investigation_iterations": 5})
        results = iter((blocked, latest))
        pool = first_engine.sync_engine.pool
        assert isinstance(pool, AsyncAdaptedQueuePool)

        async def analyze(requirement):
            assert pool.checkedout() == 0
            assert requirement.description == DESCRIPTION
            return next(results)

        operator = AsyncMock(side_effect=AssertionError("Managed run reached operator analysis"))
        orchestrator = WorkflowOrchestrator(
            analyze=operator if managed else analyze, store=first, policy=POLICY
        )
        invocation = ManagedAnalyzer(context.repository, analyze) if context is not None else None
        initial = await orchestrator.start(
            OWNER, DESCRIPTION, managed_context=context, managed_analyzer=invocation
        )
        assert initial.managed_context == context
        assert initial.state is WorkflowState.AWAITING_ANSWERS
        completed = await orchestrator.resume(
            OWNER,
            initial.id,
            expected_version=initial.version,
            submission=SUBMISSION,
            managed_analyzer=invocation,
        )
        assert completed.managed_context == context
        operator.assert_not_awaited()
    finally:
        await first_engine.dispose()

    second_engine = create_database_engine(postgres_url)
    try:
        recreated = PostgresWorkflowStore(create_session_factory(second_engine))
        saved = await recreated.get(OWNER, completed.id)
        assert saved == completed
        assert saved.managed_context == context
        with pytest.raises(WorkflowNotFound):
            await recreated.get("other", saved.id)
        assert saved.original_requirement == DESCRIPTION
        assert saved.policy == POLICY
        assert (saved.state, saved.version) == (WorkflowState.COMPLETED, 4)
        assert saved.rounds[0].number == 1
        assert saved.rounds[0].analysis == blocked
        assert saved.rounds[0].questions == blocked.analysis.blocking_questions
        assert saved.rounds[0].answers == SUBMISSION.answers
        assert saved.final_result == latest
        assert saved.round_limit_reached and saved.provisional

        async with create_session_factory(second_engine)() as session:
            row = await session.get(WorkflowRow, (OWNER, saved.id))
            assert row is not None
            assert row.created_at < row.updated_at
            assert row.created_at.tzinfo and row.updated_at.tzinfo
            keys = {
                "original_requirement",
                "policy",
                "rounds",
                "final_result",
                "round_limit_reached",
            }
            if context is not None:
                keys.add("managed_context")
                assert row.content["managed_context"] == {
                    "jira_issue_id": "10001",
                    "repository": {
                        "owner_id": OWNER,
                        "jira_project_id": "10000",
                        "connection_id": str(context.repository.connection_id),
                        "provider": "github",
                        "repository_owner": "octocat",
                        "repository_name": "example",
                    },
                }
            assert set(row.content) == keys
    finally:
        await second_engine.dispose()
    for private in (DESCRIPTION, SUBMISSION.answers[0].text, blocked.analysis.summary):
        assert private not in caplog.text


async def test_corrupt_managed_context_is_rejected_on_read_and_recovery(
    engine, store, managed_context_for
):
    sessions = create_session_factory(engine)
    context = managed_context_for(OWNER)
    with pytest.raises(ValueError, match="must match"):
        await store.create("other", DESCRIPTION, policy=POLICY, managed_context=context)
    workflow = await store.create(OWNER, DESCRIPTION, policy=POLICY, managed_context=context)
    async with sessions() as session:
        row = await session.get(WorkflowRow, (OWNER, workflow.id))
        assert row is not None
        original = row.content
    data = context.model_dump(mode="json")
    for invalid in (
        "sensitive-value",
        data | {"jira_issue_id": "sensitive-value"},
        data | {"repository": data["repository"] | {"credential_id": "sensitive-value"}},
        data | {"repository": data["repository"] | {"owner_id": "sensitive-value"}},
    ):
        async with sessions.begin() as session:
            row = await session.get(WorkflowRow, (OWNER, workflow.id))
            assert row is not None
            row.content = original | {"managed_context": invalid}
        for operation in (
            store.get(OWNER, workflow.id),
            reconcile(sessions, OutputProfile.STANDARD),
        ):
            with pytest.raises(WorkflowPersistenceError, match="Invalid persisted workflow") as exc:
                await operation
            assert "sensitive-value" not in str(exc.value)
            assert exc.value.__suppress_context__
    async with sessions.begin() as session:
        row = await session.get(WorkflowRow, (OWNER, workflow.id))
        assert row is not None
        assert row.version == workflow.version
        row.content = original
    await reconcile(sessions, OutputProfile.STANDARD)
    saved = await store.get(OWNER, workflow.id)
    assert saved.state is WorkflowState.FAILED
    assert saved.managed_context == context


async def test_owner_isolation_and_domain_errors(store, blocked):
    paused = await park(store, blocked)
    other = await store.create("other", "Other request", policy=ClarificationPolicy())
    for workflow_id in (paused.id, uuid4()):
        with pytest.raises(WorkflowNotFound, match="Workflow not found"):
            await store.get("other", workflow_id)
        with pytest.raises(WorkflowNotFound, match="Workflow not found"):
            await store.update("other", workflow_id, expected_version=9, event=StartAnalysis())
    with pytest.raises(WorkflowVersionConflict):
        await store.update(OWNER, paused.id, expected_version=0, event=StartAnalysis())
    with pytest.raises(InvalidWorkflowTransition, match="in awaiting_answers"):
        await store.update(OWNER, paused.id, expected_version=paused.version, event=StartAnalysis())
    with pytest.raises(InvalidWorkflowTransition, match="exactly one answer"):
        await store.update(
            OWNER,
            paused.id,
            expected_version=paused.version,
            event=ResumeAnalysis(SubmitAnswers(1, ())),
        )
    assert await store.get(OWNER, paused.id) == paused
    assert await store.get("other", other.id) == other


async def test_concurrent_resumes_use_independent_sessions(engine, store, blocked):
    paused = await park(store, blocked)
    sessions = create_session_factory(engine)
    updates_started = asyncio.Event()
    connections = set()

    def observe_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE workflows"):
            connections.add(conn)
            if len(connections) == 2:
                updates_started.set()

    async def analyze(requirement):
        assert (await store.get(OWNER, paused.id)).state is WorkflowState.RUNNING
        return blocked

    runner = AsyncMock(side_effect=analyze)
    first, second = (
        WorkflowOrchestrator(analyze=runner, store=PostgresWorkflowStore(sessions), policy=POLICY)
        for _ in range(2)
    )

    async def resume(orchestrator):
        try:
            return await orchestrator.resume(
                OWNER, paused.id, expected_version=paused.version, submission=SUBMISSION
            )
        except WorkflowVersionConflict:
            return None

    # Hold a row lock until both contenders have read the same version and issued UPDATE.
    event.listen(engine.sync_engine, "before_cursor_execute", observe_update)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group, sessions.begin() as lock:
        await lock.execute(
            select(WorkflowRow)
            .where(WorkflowRow.owner_id == OWNER, WorkflowRow.workflow_id == paused.id)
            .with_for_update()
        )
        attempts = [group.create_task(resume(orchestrator)) for orchestrator in (first, second)]
        await updates_started.wait()
    runner.assert_awaited_once()
    (winner,) = [outcome for task in attempts if (outcome := task.result()) is not None]
    assert winner.state is WorkflowState.COMPLETED
    assert winner.version == paused.version + 2


async def test_failed_write_rolls_back_and_hides_driver_details(engine, store, blocked, caplog):
    paused = await park(store, blocked)
    detail = "private driver detail from a workflow answer"

    def fail_after_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE workflows"):
            raise SQLAlchemyError(detail)

    event.listen(engine.sync_engine, "after_cursor_execute", fail_after_update)
    with pytest.raises(
        WorkflowPersistenceError, match="Workflow database operation failed"
    ) as error:
        await store.update(
            OWNER, paused.id, expected_version=paused.version, event=ResumeAnalysis(SUBMISSION)
        )
    assert detail not in str(error.value) and detail not in caplog.text
    event.remove(engine.sync_engine, "after_cursor_execute", fail_after_update)
    assert await store.get(OWNER, paused.id) == paused
    assert (
        await store.update(
            OWNER, paused.id, expected_version=paused.version, event=ResumeAnalysis(SUBMISSION)
        )
    ).state is WorkflowState.RUNNING


async def test_cancelled_write_rolls_back_and_releases_session(engine, store, blocked):
    paused = await park(store, blocked)
    sessions = create_session_factory(engine)
    update_started = asyncio.Event()

    def observe_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE workflows"):
            update_started.set()

    event.listen(engine.sync_engine, "before_cursor_execute", observe_update)
    async with asyncio.timeout(5), sessions.begin() as lock:
        await lock.execute(
            select(WorkflowRow)
            .where(WorkflowRow.owner_id == OWNER, WorkflowRow.workflow_id == paused.id)
            .with_for_update()
        )
        writer = asyncio.create_task(
            store.update(
                OWNER, paused.id, expected_version=paused.version, event=ResumeAnalysis(SUBMISSION)
            )
        )
        try:
            await update_started.wait()
        finally:
            writer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writer
    assert engine.sync_engine.pool.checkedout() == 0
    assert await store.get(OWNER, paused.id) == paused


async def test_connection_failure_hides_credentials(postgres_url, caplog):
    username = "absent_test_role_" + uuid4().hex
    engine = create_database_engine(postgres_url.set(username=username))
    try:
        store = PostgresWorkflowStore(create_session_factory(engine))
        with pytest.raises(
            WorkflowPersistenceError, match="Workflow database operation failed"
        ) as error:
            await store.get(OWNER, uuid4())
        assert username not in str(error.value) and username not in caplog.text
    finally:
        await engine.dispose()
