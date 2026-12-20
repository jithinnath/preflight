import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from dotenv import dotenv_values
from sqlalchemy import func, inspect, select

from preflight.persistence import create_database_engine
from preflight.persistence.database import parse_database_url
from preflight.repository_config.models import RepositoryBinding, RepositoryProvider
from preflight.workflow.models import ManagedRepositoryContext

ROOT = Path(__file__).resolve().parents[1]


async def assert_workflow_schema(url):
    engine = create_database_engine(url)
    try:
        async with engine.connect() as connection:
            tables, sequences = await connection.run_sync(
                lambda conn: (inspect(conn).get_table_names(), inspect(conn).get_sequence_names())
            )
            assert set(tables) == {"workflows", "alembic_version"}
            assert not sequences
    finally:
        await engine.dispose()


async def assert_reply_reservation_schema(url):
    engine = create_database_engine(url)
    try:
        async with engine.connect() as connection:
            tables, reply_columns, binding_columns = await connection.run_sync(
                lambda conn: (
                    set(inspect(conn).get_table_names()),
                    {column["name"] for column in inspect(conn).get_columns("a2a_task_replies")},
                    {column["name"] for column in inspect(conn).get_columns("a2a_task_workflows")},
                )
            )
            assert tables == {
                "alembic_version",
                "workflows",
                "a2a_tasks",
                "a2a_task_workflows",
                "a2a_task_replies",
            }
            assert reply_columns == {"owner_id", "task_id", "reply_id", "prompt_id"}
            assert "prompt_retry" in binding_columns
    finally:
        await engine.dispose()


async def assert_phase_two_schema(url):
    engine = create_database_engine(url)
    try:
        async with engine.connect() as connection:
            reply_columns, binding_columns = await connection.run_sync(
                lambda conn: (
                    {column["name"] for column in inspect(conn).get_columns("a2a_task_replies")},
                    {column["name"] for column in inspect(conn).get_columns("a2a_task_workflows")},
                )
            )
            assert reply_columns == {"owner_id", "task_id", "reply_id"}
            assert "prompt_retry" not in binding_columns
    finally:
        await engine.dispose()


@pytest.fixture
def managed_context_for():
    def for_owner(owner_id: str) -> ManagedRepositoryContext:
        return ManagedRepositoryContext(
            jira_issue_id="10001",
            repository=RepositoryBinding(
                owner_id=owner_id,
                jira_project_id="10000",
                connection_id=uuid4(),
                provider=RepositoryProvider.GITHUB,
                repository_owner="octocat",
                repository_name="example",
            ),
        )

    return for_owner


@pytest.fixture
def analysis_payload():
    return {
        "summary": "Allow users to reset their passwords.",
        "assumptions": ["Users have a verified email address."],
        "clarification_questions": [
            {
                "id": "reset-link-expiry",
                "question": "When should reset links expire?",
                "blocking": True,
                "rationale": "An existing security policy may require a specific expiry.",
                "suggested_default": None,
            }
        ],
        "implementation_steps": ["Send a time-limited reset link."],
        "acceptance_criteria": ["A valid link allows one password reset."],
        "edge_cases": ["A link has already been redeemed."],
        "test_scenarios": ["Redeem a valid reset link."],
    }


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session")
def postgres_url():
    raw = os.getenv("PREFLIGHT_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set PREFLIGHT_TEST_DATABASE_URL to run PostgreSQL integration tests.")
    url = parse_database_url(raw)
    assert url.database and url.database.startswith("preflight_test")
    for development_url in (
        os.getenv("DATABASE_URL"),
        dotenv_values(ROOT / ".env").get("DATABASE_URL"),
    ):
        if development_url:
            assert parse_database_url(development_url).database != url.database, (
                "The PostgreSQL test database must differ from DATABASE_URL."
            )

    async def assert_clean():
        engine = create_database_engine(url)
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(select(func.current_database())) == url.database
                tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
                assert set(tables) <= {"alembic_version"}, "Use a clean PostgreSQL test database."
                heads = await connection.run_sync(
                    lambda conn: MigrationContext.configure(conn).get_current_heads()
                )
                assert not heads, "The test database already has an Alembic revision."
        finally:
            await engine.dispose()

    asyncio.run(assert_clean())
    config = Config(ROOT / "alembic.ini")

    def migrate(operation, revision):
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("DATABASE_URL", raw)
            operation(config, revision)

    migrate(command.upgrade, "head")
    try:
        migrate(command.downgrade, "0003_reply_reservations")
        asyncio.run(assert_reply_reservation_schema(url))
        migrate(command.downgrade, "0002_a2a_tasks")
        asyncio.run(assert_phase_two_schema(url))
        migrate(command.downgrade, "0001_workflows")
        asyncio.run(assert_workflow_schema(url))
        migrate(command.upgrade, "head")
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("DATABASE_URL", raw)
            command.check(config)
        yield url
    finally:
        migrate(command.downgrade, "base")
        asyncio.run(assert_clean())


@pytest.fixture
async def engine(postgres_url):
    engine = create_database_engine(postgres_url)
    try:
        yield engine
    finally:
        await engine.dispose()
