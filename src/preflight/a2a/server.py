import argparse
import asyncio
import logging
import os
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path
from time import time
from typing import Literal, cast
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import uvicorn
from a2a.server.agent_execution import RequestContext, RequestContextBuilder
from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.cluster.task_store import VersionedTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.events import Event
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import INTERRUPTED_TASK_STATES, TERMINAL_TASK_STATES
from a2a.utils.errors import (
    InternalError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from asyncpg.exceptions import InterfaceError, PostgresError  # pyright: ignore[reportMissingTypeStubs]
from dotenv import load_dotenv
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from uvicorn.config import LOGGING_CONFIG

from preflight.a2a.auth import (
    SETTINGS_PREFIX,
    A2AAuthMiddleware,
    ForgeAuthConfig,
    ForgeCallContextBuilder,
    LocalCallContextBuilder,
    authenticated_task_owner,
    forge_token_expiry,
    is_loopback,
)
from preflight.a2a.card import create_agent_card
from preflight.a2a.diagnostics import (
    A2ADiagnosticsMiddleware,
    DiagnosticRequest,
    UvicornExceptionFilter,
    protect_sdk_logs,
)
from preflight.a2a.executor import PreFlightAgentExecutor
from preflight.a2a.jira_authorization import ForgeJiraContextAuthorizer, JiraContextAuthorizer
from preflight.a2a.jira_credentials import take_jira_credentials
from preflight.a2a.jira_probe import probe_assignment
from preflight.a2a.managed_assignment import ManagedAssignmentPreparer, managed_request_scope
from preflight.a2a.presentation import OutputProfile
from preflight.a2a.repository_onboarding import RepositoryOnboarding
from preflight.a2a.repository_settings_routes import handle_repository_settings
from preflight.agent.models import ToolExecutionEvent
from preflight.diagnostics import event, identifier, logger
from preflight.mcp.github import GitHubRepository
from preflight.models import AnalysisResult, Requirement
from preflight.persistence import (
    PostgresRepositoryConfigurationStore,
    PostgresWorkflowStore,
    create_database_engine,
    create_session_factory,
    load_database_url,
)
from preflight.persistence.database import parse_database_url
from preflight.persistence.recovery import reconcile
from preflight.persistence.schema import (
    CredentialRow,
    InstallationRow,
    ProjectRow,
    RepositoryConnectionRow,
    RepositoryConsentRow,
    TaskReplyRow,
    TaskRow,
    TaskWorkflowRow,
    WorkflowRow,
)
from preflight.persistence.task_store import PostgresTaskStore
from preflight.repository_config.encryption import (
    CredentialEncryptionService,
    CredentialKeyConfigurationError,
    CredentialPlaintext,
    EnvironmentCredentialKeyProvider,
)
from preflight.repository_config.resolver import RepositoryResolver, ResolvedRepository
from preflight.runtime import analyze_managed_requirement, analyze_requirement
from preflight.tools.repository import RepositoryTools
from preflight.workflow.orchestrator import InvalidAnalyzer, ManagedAnalyzer, WorkflowOrchestrator
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import InMemoryWorkflowStore, WorkflowStore

_A2A_TOOL_NAMES = {
    "list_files",
    "read_file",
    "search_code",
    "github__get_file_contents",
    "github__search_code",
}
type RepositoryMode = Literal["operator", "managed"]
_MANAGED_STREAM_SECONDS = 120.0
_JIRA_SUBSCRIPTION_AUTH_SECONDS = 30.0
_SUBSCRIPTION_POLL_SECONDS = 1.0


class _ManagedDispatcher(JsonRpcDispatcher):
    """Expose only RPC methods with a managed authorization path."""

    def __init__(
        self, handler: DefaultRequestHandler, *, context_builder: LocalCallContextBuilder
    ) -> None:
        super().__init__(handler, context_builder=context_builder)
        self.METHOD_TO_MODEL = {
            method: self.METHOD_TO_MODEL[method]
            for method in (
                "SendMessage",
                "SendStreamingMessage",
                "GetTask",
                "CancelTask",
                "SubscribeToTask",
            )
        }


def _trace_tool(tool: ToolExecutionEvent) -> None:
    event(
        "runner.tool",
        level=logging.DEBUG,
        iteration=tool.iteration,
        tool=tool.tool_name if tool.tool_name in _A2A_TOOL_NAMES else identifier(tool.tool_name),
        source=tool.source if tool.source in ("local", "mcp:github") else identifier(tool.source),
        outcome=tool.outcome,
        duration_ms=round(tool.duration_ms, 3),
    )


class _WorkflowContextBuilder(RequestContextBuilder):
    def __init__(
        self,
        store: TaskStore | VersionedTaskStore,
        executor: PreFlightAgentExecutor,
        probe_authorizer: JiraContextAuthorizer | None = None,
        managed_assignment: ManagedAssignmentPreparer | None = None,
    ) -> None:
        if probe_authorizer is not None and managed_assignment is not None:
            raise ValueError("The Jira authorization probe is unavailable in managed mode.")
        self._store = store
        self._probe_authorizer = probe_authorizer
        self._managed_assignment = managed_assignment
        self._executor = executor

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        # Both send methods build this context before ActiveTask spawns a worker.
        if self._managed_assignment is not None:
            if params is None:
                take_jira_credentials()
                raise UnsupportedOperationError(message="A managed message is required.")
            task_id = task_id or params.message.task_id or (task.id if task is not None else None)
            if task_id is None:
                return await self._managed_assignment.prepare(context, params, context_id)
        if self._probe_authorizer is not None:
            try:
                if params is not None and task_id is None:
                    await probe_assignment(params.message, self._probe_authorizer)
            finally:
                # Discard unused credentials on replies and ineligible assignments.
                take_jira_credentials()
        if task_id is None or params is None:
            return RequestContext(call_context=context, request=params, context_id=context_id)
        # The SDK validates identity before calling the builder and reloads the
        # task at execution time. Pin this reply to the currently published round.
        return await self._executor.continuation_context(
            context,
            params,
            task_id=task_id,
            context_id=context_id,
            task=task,
            task_store=self._store,
            managed_preparer=self._managed_assignment,
        )


class _WorkflowRequestHandler(DefaultRequestHandler):
    def __init__(
        self,
        executor: PreFlightAgentExecutor,
        task_store: TaskStore | VersionedTaskStore,
        card: AgentCard,
        *,
        workflow_store: WorkflowStore,
        probe_authorizer: JiraContextAuthorizer | None,
        managed_assignment: ManagedAssignmentPreparer | None,
    ) -> None:
        super().__init__(
            agent_executor=executor,
            task_store=task_store,
            agent_card=card,
            request_context_builder=_WorkflowContextBuilder(
                task_store, executor, probe_authorizer, managed_assignment
            ),
            interrupted_task_timeout=1.0,
        )
        self._executor = executor
        self._workflow_store = workflow_store
        self._managed_assignment = managed_assignment
        self._routing_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )

    def _routing_lock(self, context: ServerCallContext, task_id: str) -> asyncio.Lock:
        key = (authenticated_task_owner(context), task_id)
        return self._routing_locks.setdefault(key, asyncio.Lock())

    async def _setup_active_task(
        self, params: SendMessageRequest, call_context: ServerCallContext
    ) -> tuple[ActiveTask, RequestContext]:
        setup = super()._setup_active_task
        if not params.message.task_id:
            return await setup(params, call_context)
        await self._authorize_task(params.message.task_id, call_context)
        # Keep the SDK's idle cancellation fallback from racing the creation
        # of an active registry entry for a continuing task.
        async with self._routing_lock(call_context, params.message.task_id):
            return await setup(params, call_context)

    async def on_message_send(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        send = cast(
            "Callable[[SendMessageRequest, ServerCallContext], Awaitable[Message | Task]]",
            super().on_message_send,  # pyright: ignore[reportUnknownMemberType]
        )
        result = await send(params, context)
        if self._managed_assignment is not None:
            await self._managed_assignment.check_result_access(context)
        return result

    async def on_message_send_stream(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event, None]:
        stream = cast(
            "Callable[[SendMessageRequest, ServerCallContext], AsyncGenerator[Event, None]]",
            super().on_message_send_stream,  # pyright: ignore[reportUnknownMemberType]
        )
        assignment = self._managed_assignment
        async with aclosing(stream(params, context)) as events:
            if assignment is None:
                async for event in events:
                    yield event
                return
            loop = asyncio.get_running_loop()
            deadline = loop.time() + min(
                _MANAGED_STREAM_SECONDS, forge_token_expiry(context) - time()
            )
            while loop.time() < deadline:
                try:
                    async with asyncio.timeout_at(deadline):
                        event = await anext(events)
                        await assignment.check_result_access(context)
                except (StopAsyncIteration, TimeoutError):
                    return
                yield event

    async def _authorize_task(self, task_id: str, context: ServerCallContext) -> None:
        if self._managed_assignment is not None:
            await self._managed_assignment.authorize_task(context, task_id, self._workflow_store)

    async def on_get_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task | None:
        await self._authorize_task(params.id, context)
        task = await self._read_task(params, context)
        if self._managed_assignment is not None:
            await self._managed_assignment.check_result_access(context)
        return task

    async def _read_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task | None:
        get_task = cast(
            "Callable[[GetTaskRequest, ServerCallContext], Awaitable[Task | None]]",
            super().on_get_task,  # pyright: ignore[reportUnknownMemberType]
        )
        return await get_task(params, context)

    async def on_subscribe_to_task(
        self, params: SubscribeToTaskRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event, None]:
        assignment = self._managed_assignment
        if assignment is None:
            subscribe = cast(
                Callable[[SubscribeToTaskRequest, ServerCallContext], AsyncGenerator[Event, None]],
                super().on_subscribe_to_task,  # pyright: ignore[reportUnknownMemberType]
            )
            async with aclosing(subscribe(params, context)) as events:
                async for update in events:
                    yield update
            return

        loop = asyncio.get_running_loop()
        expiry = forge_token_expiry(context)
        # Count Jira freshness from before the issue lookup. Credentials are
        # consumed at admission, so a new request is required to renew access.
        deadline = loop.time() + min(
            _MANAGED_STREAM_SECONDS, _JIRA_SUBSCRIPTION_AUTH_SECONDS, expiry - time()
        )

        def check_deadline() -> None:
            if time() >= expiry or loop.time() >= deadline:
                raise TimeoutError

        async def check_access() -> None:
            await assignment.check_result_access(context)
            check_deadline()

        query = GetTaskRequest(id=params.id, tenant=params.tenant)
        try:
            async with asyncio.timeout_at(deadline):
                check_deadline()
                await self._authorize_task(params.id, context)
                check_deadline()
                previous = await self._read_task(query, context)
                await check_access()
        except TimeoutError:
            raise UnsupportedOperationError(
                message="Subscription authorization expired. Reconnect with a fresh Forge token."
            ) from None
        if previous is None:
            raise TaskNotFoundError
        if previous.status.state in TERMINAL_TASK_STATES:
            raise UnsupportedOperationError(
                message="The task has ended. Use GetTask to retrieve its saved status and results."
            )
        yield previous
        # The SDK's local queue can disappear on idle release or cancellation.
        # Read committed projections to observe those changes without creating
        # an active task, replaying old events or dispatching another request.
        while (
            previous.status.state not in INTERRUPTED_TASK_STATES
            and time() < expiry
            and loop.time() < deadline
        ):
            try:
                async with asyncio.timeout_at(deadline):
                    await asyncio.sleep(_SUBSCRIPTION_POLL_SECONDS)
                    await check_access()
                    current = await self._read_task(query, context)
                    if current is None:
                        return
            except (TimeoutError, UnsupportedOperationError, TaskNotFoundError, InternalError):
                return
            for update in _subscription_updates(previous, current):
                try:
                    async with asyncio.timeout_at(deadline):
                        await check_access()
                except (TimeoutError, UnsupportedOperationError):
                    return
                yield update
            if current.status.state in TERMINAL_TASK_STATES:
                return
            previous = current

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        cancel = cast(
            "Callable[[CancelTaskRequest, ServerCallContext], Awaitable[Task | None]]",
            super().on_cancel_task,  # pyright: ignore[reportUnknownMemberType]
        )
        await self._authorize_task(params.id, context)
        async with self._routing_lock(context, params.id):
            task = await cancel(params, context)
            if task is not None and task.status.state == TaskState.TASK_STATE_CANCELED:
                # In-memory cancellation after idle release bypasses the executor.
                await self._executor.cancel_waiting(task.id, context)
        if self._managed_assignment is not None:
            await self._managed_assignment.check_result_access(context)
        return task


def _subscription_updates(previous: Task, current: Task) -> Generator[Event]:
    artifacts = {artifact.artifact_id: artifact for artifact in previous.artifacts}
    for artifact in current.artifacts:
        if artifact != artifacts.get(artifact.artifact_id):
            yield TaskArtifactUpdateEvent(
                task_id=current.id,
                context_id=current.context_id,
                artifact=artifact,
                last_chunk=True,
            )
    if current.status != previous.status:
        yield TaskStatusUpdateEvent(
            task_id=current.id, context_id=current.context_id, status=current.status
        )


def _validate_repository_mode(
    mode: RepositoryMode, *, has_repository: bool, forge: bool, postgres: bool, probe: bool
) -> None:
    if mode == "operator":
        if not has_repository:
            raise ValueError("Operator mode requires exactly one of --repo or --github-repo.")
        if probe and not forge:
            raise ValueError("The Jira authorization probe requires Forge authentication.")
    elif mode == "managed":
        if has_repository or probe:
            raise ValueError("Managed mode rejects --repo, --github-repo and --jira-auth-probe.")
        if not forge or not postgres:
            raise ValueError(
                "Managed mode requires Forge authentication and PostgreSQL persistence."
            )
    else:
        raise ValueError("Invalid repository mode.")


def create_app(
    repository: RepositoryTools | GitHubRepository | None = None,
    *,
    advertised_url: str,
    repository_mode: RepositoryMode = "operator",
    max_iterations: int = 15,
    forge_auth: ForgeAuthConfig | None = None,
    jira_auth_probe: bool = False,
    wire_diagnostics: bool = False,
    output_profile: OutputProfile = OutputProfile.STANDARD,
    orchestrator: WorkflowOrchestrator | None = None,
    persistence: Literal["memory", "postgres"] = "memory",
    database_url: URL | None = None,
) -> FastAPI:
    if max_iterations < 1:
        raise ValueError("max_iterations must be positive")

    forge = forge_auth is not None
    managed = repository_mode == "managed"
    _validate_repository_mode(
        repository_mode,
        has_repository=repository is not None,
        forge=forge,
        postgres=persistence == "postgres",
        probe=jira_auth_probe,
    )
    if forge_auth is not None and not managed and not forge_auth.installation_ids:
        raise ValueError("FORGE_INSTALLATION_IDS is required in Forge operator mode.")
    if persistence == "postgres" and orchestrator is not None:
        raise ValueError("PostgreSQL mode configures its own workflow orchestrator.")
    encryption = (
        CredentialEncryptionService(EnvironmentCredentialKeyProvider()) if managed else None
    )
    if managed and database_url is not None:
        database_url = parse_database_url(database_url.render_as_string(hide_password=False))
    url = (database_url or load_database_url()) if persistence == "postgres" else None

    async def analyze(requirement: Requirement) -> AnalysisResult:
        if repository is None:
            raise InvalidAnalyzer("The operator analyzer requires a configured repository.")
        return await analyze_requirement(
            requirement,
            repository,
            max_iterations,
            trace=_trace_tool if logger.isEnabledFor(logging.DEBUG) else None,
        )

    @contextmanager
    def managed_analyzer(resolved: ResolvedRepository) -> Generator[ManagedAnalyzer]:
        binding = resolved.binding
        github = GitHubRepository(binding.repository_owner, binding.repository_name)
        credential: CredentialPlaintext | None = resolved.credential
        del resolved

        async def run(requirement: Requirement) -> AnalysisResult:
            nonlocal credential
            if credential is None:
                raise InvalidAnalyzer("The managed analysis invocation has ended.")
            try:
                return await analyze_managed_requirement(
                    requirement,
                    github,
                    max_iterations,
                    credential=credential,
                    trace=_trace_tool if logger.isEnabledFor(logging.DEBUG) else None,
                )
            finally:
                credential = None

        try:
            yield ManagedAnalyzer(binding, run)
        finally:
            credential = None

    probe_authorizer = ForgeJiraContextAuthorizer() if jira_auth_probe else None
    card = create_agent_card(advertised_url, forge=forge, output_profile=output_profile)
    if managed:
        card.description = (
            "Analyzes Jira requirements against a repository delegated to the Jira project."
        )
    context_builder = ForgeCallContextBuilder() if forge else LocalCallContextBuilder()

    def make_handler(
        workflow: WorkflowOrchestrator,
        tasks: InMemoryTaskStore | PostgresTaskStore,
        managed_assignment: ManagedAssignmentPreparer | None = None,
    ) -> _WorkflowRequestHandler:
        executor = PreFlightAgentExecutor(
            workflow,
            owner_resolver=authenticated_task_owner,
            output_profile=output_profile,
            creation_receipt=tasks.creation_receipt
            if isinstance(tasks, PostgresTaskStore)
            else None,
            managed_analyzer_factory=managed_analyzer if managed else None,
            managed_assignment=managed_assignment,
        )
        return _WorkflowRequestHandler(
            executor,
            tasks,
            card,
            workflow_store=workflow.store,
            probe_authorizer=probe_authorizer,
            managed_assignment=managed_assignment,
        )

    memory_handler = None
    dispatcher = None
    onboarding = None
    if url is None:
        memory_handler = make_handler(
            orchestrator
            or WorkflowOrchestrator(
                analyze=analyze, store=InMemoryWorkflowStore(), policy=ClarificationPolicy()
            ),
            InMemoryTaskStore(owner_resolver=authenticated_task_owner),
        )
        dispatcher = JsonRpcDispatcher(memory_handler, context_builder=context_builder)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        nonlocal dispatcher, onboarding
        if url is None:
            try:
                yield
            finally:
                if memory_handler is not None:
                    await memory_handler.aclose()
            return

        engine = create_database_engine(url)
        try:
            try:
                tables = (WorkflowRow, TaskRow, TaskWorkflowRow, TaskReplyRow)
                if managed:
                    tables += (
                        InstallationRow,
                        ProjectRow,
                        CredentialRow,
                        RepositoryConnectionRow,
                        RepositoryConsentRow,
                    )
                async with engine.connect() as connection:
                    for table in tables:
                        await connection.execute(select(table).limit(0))
            except (SQLAlchemyError, PostgresError, InterfaceError, OSError):
                raise RuntimeError(
                    "PostgreSQL startup check failed. Verify connectivity and migrations."
                ) from None
            sessions = create_session_factory(engine)
            managed_assignment = None
            if encryption is not None:
                configurations = PostgresRepositoryConfigurationStore(sessions)
                jira = ForgeJiraContextAuthorizer()
                onboarding = RepositoryOnboarding(configurations, jira, encryption)
                managed_assignment = ManagedAssignmentPreparer(
                    jira,
                    RepositoryResolver(
                        configurations,
                        encryption,
                        require_consent=True,
                    ),
                )
            try:
                await reconcile(sessions, output_profile)
            except Exception as exc:
                event("recovery.failed", level=logging.ERROR, exception_type=type(exc).__name__)
                raise RuntimeError("PostgreSQL startup reconciliation failed.") from None
            handler = make_handler(
                WorkflowOrchestrator(
                    analyze=analyze,
                    store=PostgresWorkflowStore(sessions),
                    policy=ClarificationPolicy(),
                ),
                PostgresTaskStore(sessions, owner_resolver=authenticated_task_owner),
                managed_assignment,
            )
            dispatcher = (
                _ManagedDispatcher(handler, context_builder=context_builder)
                if managed
                else JsonRpcDispatcher(handler, context_builder=context_builder)
            )
            try:
                yield
            finally:
                dispatcher = None
                await handler.aclose()
        finally:
            onboarding = None
            await engine.dispose()

    app = FastAPI(title=card.name, lifespan=lifespan)
    protect_sdk_logs()
    app.add_middleware(
        A2AAuthMiddleware,
        forge_auth=forge_auth,
        managed=managed,
        capture_jira_credentials=managed or jira_auth_probe,
        managed_request_scope=managed_request_scope if managed else None,
    )
    app.add_middleware(A2ADiagnosticsMiddleware, wire_diagnostics=wire_diagnostics)

    async def handle_requests(request: Request) -> Response:
        if dispatcher is None:
            raise InternalError(message="A2A persistence has not started.")
        response = await dispatcher.handle_requests(
            DiagnosticRequest(request.scope, request.receive)
        )
        if managed:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(
            card, cache_control="private, no-store" if forge else None
        ),
        jsonrpc_routes=[Route("/", endpoint=handle_requests, methods=["POST"])],
    )
    if managed:

        async def settings(request: Request) -> Response:
            if onboarding is None:
                return JSONResponse(
                    {"detail": "PreFlight settings are temporarily unavailable."}, 503
                )
            return await handle_repository_settings(request, onboarding)

        app.router.routes.append(
            Route(f"{SETTINGS_PREFIX}/{{operation}}", endpoint=settings, methods=["GET", "POST"])
        )
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreFlight A2A 1.0 server")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--repo", type=Path, help="Authorized local repository root")
    destination.add_argument(
        "--github-repo", metavar="OWNER/REPO", help="Authorized GitHub repository"
    )
    parser.add_argument(
        "--repository-mode",
        choices=("operator", "managed"),
        default="operator",
        help="Repository selection mode (default: %(default)s)",
    )
    parser.add_argument(
        "--persistence",
        choices=("memory", "postgres"),
        default="memory",
        help="A2A and workflow storage mode (default: %(default)s)",
    )
    parser.add_argument(
        "--auth-mode",
        choices=("local", "forge"),
        default="local",
        help="Request authentication mode (default: %(default)s)",
    )
    parser.add_argument(
        "--jira-auth-probe",
        action="store_true",
        help="Temporarily probe Jira REST authorization on initial assignments (Forge only)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s)")
    parser.add_argument("--port", type=int, default=9999, help="Bind port (default: %(default)s)")
    parser.add_argument(
        "--advertised-url", help="Public JSON-RPC URL (default: loopback with bind port)"
    )
    parser.add_argument(
        "--max-iterations", type=int, default=15, help="Investigation turns (default: %(default)s)"
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        type=str.upper,
        default="INFO",
        help="PreFlight JSON diagnostics on stderr (default: %(default)s)",
    )
    parser.add_argument(
        "--wire-diagnostics",
        action="store_true",
        help="Log sanitized HTTP response and SSE frame metadata at INFO",
    )
    parser.add_argument(
        "--output-profile",
        type=OutputProfile,
        choices=list(OutputProfile),
        default=OutputProfile.STANDARD,
        help="Analysis presentation profile (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.max_iterations < 1:
        parser.error("--max-iterations must be positive")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        _validate_repository_mode(
            args.repository_mode,
            has_repository=args.repo is not None or args.github_repo is not None,
            forge=args.auth_mode == "forge",
            postgres=args.persistence == "postgres",
            probe=args.jira_auth_probe,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.repository_mode == "operator":
        load_dotenv()
    forge_auth = None
    if args.auth_mode == "forge":
        try:
            installations = os.getenv("FORGE_INSTALLATION_IDS", "").strip()
            forge_auth = ForgeAuthConfig(
                app_id=os.getenv("FORGE_APP_ID", "").strip(),
                installation_ids=(
                    frozenset(part.strip() for part in installations.split(","))
                    if installations
                    else frozenset()
                ),
                environment_type=os.getenv("FORGE_ENVIRONMENT_TYPE", "").strip() or None,
            )
        except ValueError as exc:
            parser.error(str(exc))
    elif args.host != "localhost" and not is_loopback(args.host):
        parser.error("--auth-mode local requires a loopback bind host")

    # Resolve the local alias to a loopback literal without relying on host resolution.
    host = "127.0.0.1" if args.auth_mode == "local" and args.host == "localhost" else args.host
    default_host = host if is_loopback(host) else "127.0.0.1"
    if ":" in default_host:
        default_host = f"[{default_host}]"
    advertised_url = args.advertised_url or f"http://{default_host}:{args.port}/"
    try:
        url = urlsplit(advertised_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or url.port == 0
        ):
            raise ValueError
    except ValueError:
        parser.error(
            "--advertised-url needs an HTTP(S) URL without credentials, a query or a fragment"
        )

    repository: RepositoryTools | GitHubRepository | None = None
    if args.github_repo is not None:
        try:
            repository = GitHubRepository.parse(args.github_repo)
        except ValueError:
            parser.error("--github-repo must use owner/repo format")
    elif args.repo is not None:
        try:
            repository = RepositoryTools(args.repo)
        except (OSError, RuntimeError, ValueError):
            parser.error("--repo must point to a valid repository directory")

    try:
        app = create_app(
            repository,
            advertised_url=advertised_url,
            repository_mode=args.repository_mode,
            max_iterations=args.max_iterations,
            forge_auth=forge_auth,
            jira_auth_probe=args.jira_auth_probe,
            wire_diagnostics=args.wire_diagnostics,
            output_profile=args.output_profile,
            persistence=args.persistence,
        )
    except (ValueError, CredentialKeyConfigurationError) as exc:
        parser.error(str(exc))
    log_config = deepcopy(LOGGING_CONFIG)
    log_config["filters"] = {"safe_uvicorn": {"()": UvicornExceptionFilter}}
    log_config["handlers"]["default"]["filters"] = ["safe_uvicorn"]
    log_config["handlers"]["preflight"] = {
        "class": "logging.StreamHandler",
        "stream": "ext://sys.stderr",
    }
    log_config["loggers"]["preflight.diagnostics"] = {
        "handlers": ["preflight"],
        "level": args.log_level,
        "propagate": False,
    }
    # asyncio binds an IPv6 wildcard as IPv6-only. Accept both IP families on Railway.
    listener = (
        socket.create_server(("::", args.port), family=socket.AF_INET6, dualstack_ipv6=True)
        if host == "::"
        else nullcontext()
    )
    with listener as sock:
        uvicorn.run(
            app,
            host=host,
            port=args.port,
            fd=sock.fileno() if sock is not None else None,
            workers=1 if args.persistence == "postgres" else None,
            proxy_headers=False,
            access_log=False,
            log_config=log_config,
        )
    return 0
