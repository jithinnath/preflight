import argparse
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import uvicorn
from a2a.server.agent_execution import RequestContext, RequestContextBuilder
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCard, CancelTaskRequest, SendMessageRequest, Task, TaskState
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from dotenv import load_dotenv
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from uvicorn.config import LOGGING_CONFIG

from preflight.a2a.auth import (
    A2AAuthMiddleware,
    ForgeAuthConfig,
    ForgeCallContextBuilder,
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
    def __init__(self, store: InMemoryTaskStore, executor: PreFlightAgentExecutor) -> None:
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
        task = task or await self._store.get(task_id, context)
        if task is None or task.id != task_id:
            raise TaskNotFoundError()
        if context_id != task.context_id:
            raise InvalidParamsError(message="The context ID does not match the task.")
        return self._executor.continuation_context(context, params, task)


class _WorkflowRequestHandler(DefaultRequestHandler):
    def __init__(
        self, executor: PreFlightAgentExecutor, task_store: InMemoryTaskStore, card: AgentCard
    ) -> None:
        super().__init__(
            agent_executor=executor,
            task_store=task_store,
            agent_card=card,
            request_context_builder=_WorkflowContextBuilder(task_store, executor),
            interrupted_task_timeout=1.0,
        )
        self._executor = executor

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        cancel = cast(
            "Callable[[CancelTaskRequest, ServerCallContext], Awaitable[Task | None]]",
            super().on_cancel_task,  # pyright: ignore[reportUnknownMemberType]
        )
        task = await cancel(params, context)
        if task is not None and task.status.state == TaskState.TASK_STATE_CANCELED:
            # After SDK idle release, cancellation goes directly through task storage.
            self._executor.cancel_waiting(task.id, context)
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

    def task_owner(context: ServerCallContext) -> str:
        return context.tenant if forge else "local"

    if orchestrator is None:
        orchestrator = WorkflowOrchestrator(
            analyze=analyze, store=InMemoryWorkflowStore(), policy=ClarificationPolicy()
        )
    executor = PreFlightAgentExecutor(
        orchestrator, owner_resolver=task_owner, output_profile=output_profile
    )
    handler = _WorkflowRequestHandler(executor, InMemoryTaskStore(owner_resolver=task_owner), card)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await handler.aclose()

    app = FastAPI(title=card.name, lifespan=lifespan)
    protect_sdk_logs()
    app.add_middleware(A2AAuthMiddleware, forge_auth=forge_auth)
    app.add_middleware(A2ADiagnosticsMiddleware, wire_diagnostics=wire_diagnostics)
    dispatcher = JsonRpcDispatcher(
        handler, context_builder=ForgeCallContextBuilder() if forge else None
    )

    async def handle_requests(request: Request) -> Response:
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

    app = create_app(
        repository,
        advertised_url=advertised_url,
        max_iterations=args.max_iterations,
        forge_auth=forge_auth,
        wire_diagnostics=args.wire_diagnostics,
        output_profile=args.output_profile,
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
        app, host=host, port=args.port, proxy_headers=False, access_log=False, log_config=log_config
    )
    return 0
