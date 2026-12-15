import argparse
import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import uvicorn
from a2a.server.agent_execution import RequestContext, RequestContextBuilder
from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.cluster.task_store import StoredTask, VersionedTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import AgentCard, CancelTaskRequest, SendMessageRequest, Task, TaskState
from a2a.utils.errors import InternalError, InvalidParamsError, TaskNotFoundError
from asyncpg.exceptions import InterfaceError, PostgresError  # pyright: ignore[reportMissingTypeStubs]
from dotenv import load_dotenv
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from uvicorn.config import LOGGING_CONFIG

from preflight.a2a.auth import (
    A2AAuthMiddleware,
    ForgeAuthConfig,
    ForgeCallContextBuilder,
    LocalCallContextBuilder,
    authenticated_task_owner,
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
from preflight.a2a.presentation import OutputProfile
from preflight.agent.models import ToolExecutionEvent
from preflight.diagnostics import event, identifier, logger
from preflight.mcp.github import GitHubRepository
from preflight.models import AnalysisResult, Requirement
from preflight.persistence import (
    PostgresWorkflowStore,
    create_database_engine,
    create_session_factory,
    load_database_url,
)
from preflight.persistence.recovery import reconcile
from preflight.persistence.schema import TaskReplyRow, TaskRow, TaskWorkflowRow, WorkflowRow
from preflight.persistence.task_store import PostgresTaskStore
from preflight.runtime import analyze_requirement
from preflight.tools.repository import RepositoryTools
from preflight.workflow.orchestrator import WorkflowOrchestrator
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import InMemoryWorkflowStore

_A2A_TOOL_NAMES = {
    "list_files",
    "read_file",
    "search_code",
    "github__get_file_contents",
    "github__search_code",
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
        self, store: TaskStore | VersionedTaskStore, executor: PreFlightAgentExecutor
    ) -> None:
        self._store = store
        self._executor = executor

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        if task_id is None or params is None:
            return RequestContext(call_context=context, request=params, context_id=context_id)
        # The SDK validates identity before calling the builder and reloads the
        # task at execution time. Pin this reply to the currently published round.
        if task is None:
            stored = await self._store.get(task_id, context)
            task = stored.task if isinstance(stored, StoredTask) else stored
        if task is None or task.id != task_id:
            raise TaskNotFoundError()
        if context_id != task.context_id:
            raise InvalidParamsError(message="The context ID does not match the task.")
        return await self._executor.continuation_context(context, params, task)


class _WorkflowRequestHandler(DefaultRequestHandler):
    def __init__(
        self,
        executor: PreFlightAgentExecutor,
        task_store: TaskStore | VersionedTaskStore,
        card: AgentCard,
    ) -> None:
        super().__init__(
            agent_executor=executor,
            task_store=task_store,
            agent_card=card,
            request_context_builder=_WorkflowContextBuilder(task_store, executor),
            interrupted_task_timeout=1.0,
        )
        self._executor = executor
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
        # Keep the SDK's idle cancellation fallback from racing the creation
        # of an active registry entry for a continuing task.
        async with self._routing_lock(call_context, params.message.task_id):
            return await setup(params, call_context)

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        cancel = cast(
            "Callable[[CancelTaskRequest, ServerCallContext], Awaitable[Task | None]]",
            super().on_cancel_task,  # pyright: ignore[reportUnknownMemberType]
        )
        async with self._routing_lock(context, params.id):
            task = await cancel(params, context)
            if task is not None and task.status.state == TaskState.TASK_STATE_CANCELED:
                # In-memory cancellation after idle release bypasses the executor.
                await self._executor.cancel_waiting(task.id, context)
        return task


def create_app(
    repository: RepositoryTools | GitHubRepository,
    *,
    advertised_url: str,
    max_iterations: int = 15,
    forge_auth: ForgeAuthConfig | None = None,
    wire_diagnostics: bool = False,
    output_profile: OutputProfile = OutputProfile.STANDARD,
    orchestrator: WorkflowOrchestrator | None = None,
    persistence: Literal["memory", "postgres"] = "memory",
    database_url: URL | None = None,
) -> FastAPI:
    if max_iterations < 1:
        raise ValueError("max_iterations must be positive")

    async def analyze(requirement: Requirement) -> AnalysisResult:
        return await analyze_requirement(
            requirement,
            repository,
            max_iterations,
            trace=_trace_tool if logger.isEnabledFor(logging.DEBUG) else None,
        )

    forge = forge_auth is not None
    card = create_agent_card(advertised_url, forge=forge, output_profile=output_profile)

    if persistence == "postgres" and orchestrator is not None:
        raise ValueError("PostgreSQL mode configures its own workflow orchestrator.")
    url = (database_url or load_database_url()) if persistence == "postgres" else None
    context_builder = ForgeCallContextBuilder() if forge else LocalCallContextBuilder()

    def make_handler(
        workflow: WorkflowOrchestrator, tasks: InMemoryTaskStore | PostgresTaskStore
    ) -> _WorkflowRequestHandler:
        executor = PreFlightAgentExecutor(
            workflow,
            owner_resolver=authenticated_task_owner,
            output_profile=output_profile,
            creation_receipt=tasks.creation_receipt
            if isinstance(tasks, PostgresTaskStore)
            else None,
        )
        return _WorkflowRequestHandler(executor, tasks, card)

    memory_handler = None
    dispatcher = None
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
        nonlocal dispatcher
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
                async with engine.connect() as connection:
                    for table in (WorkflowRow, TaskRow, TaskWorkflowRow, TaskReplyRow):
                        await connection.execute(select(table).limit(0))
            except (SQLAlchemyError, PostgresError, InterfaceError, OSError):
                raise RuntimeError(
                    "PostgreSQL startup check failed. Verify connectivity and migrations."
                ) from None
            sessions = create_session_factory(engine)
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
            )
            dispatcher = JsonRpcDispatcher(handler, context_builder=context_builder)
            try:
                yield
            finally:
                dispatcher = None
                await handler.aclose()
        finally:
            await engine.dispose()

    app = FastAPI(title=card.name, lifespan=lifespan)
    protect_sdk_logs()
    app.add_middleware(A2AAuthMiddleware, forge_auth=forge_auth)
    app.add_middleware(A2ADiagnosticsMiddleware, wire_diagnostics=wire_diagnostics)

    async def handle_requests(request: Request) -> Response:
        if dispatcher is None:
            raise InternalError(message="A2A persistence has not started.")
        return await dispatcher.handle_requests(DiagnosticRequest(request.scope, request.receive))

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(
            card, cache_control="private, no-store" if forge else None
        ),
        jsonrpc_routes=[Route("/", endpoint=handle_requests, methods=["POST"])],
    )
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreFlight A2A 1.0 server")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--repo", type=Path, help="Authorized local repository root")
    destination.add_argument(
        "--github-repo", metavar="OWNER/REPO", help="Authorized GitHub repository"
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

    load_dotenv()
    forge_auth = None
    if args.auth_mode == "forge":
        try:
            forge_auth = ForgeAuthConfig(
                app_id=os.getenv("FORGE_APP_ID", "").strip(),
                installation_ids=frozenset(
                    part.strip() for part in os.getenv("FORGE_INSTALLATION_IDS", "").split(",")
                ),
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

    repository: RepositoryTools | GitHubRepository
    if args.github_repo is not None:
        try:
            repository = GitHubRepository.parse(args.github_repo)
        except ValueError:
            parser.error("--github-repo must use owner/repo format")
    else:
        try:
            repository = RepositoryTools(args.repo)
        except (OSError, RuntimeError, ValueError):
            parser.error("--repo must point to a valid repository directory")

    try:
        database_url = load_database_url() if args.persistence == "postgres" else None
    except ValueError as exc:
        parser.error(str(exc))
    app = create_app(
        repository,
        advertised_url=advertised_url,
        max_iterations=args.max_iterations,
        forge_auth=forge_auth,
        wire_diagnostics=args.wire_diagnostics,
        output_profile=args.output_profile,
        persistence=args.persistence,
        database_url=database_url,
    )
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
    uvicorn.run(
        app,
        host=host,
        port=args.port,
        workers=1 if args.persistence == "postgres" else None,
        proxy_headers=False,
        access_log=False,
        log_config=log_config,
    )
    return 0
