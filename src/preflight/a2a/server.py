import argparse
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from a2a.server.agent_execution import RequestContext, RequestContextBuilder
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import SendMessageRequest, Task
from a2a.utils.errors import UnsupportedOperationError
from dotenv import load_dotenv
from fastapi import FastAPI

from preflight.a2a.card import create_agent_card
from preflight.a2a.executor import PreFlightAgentExecutor
from preflight.mcp.github import GitHubRepository
from preflight.models import AnalysisResult, Requirement
from preflight.runtime import analyze_requirement
from preflight.tools.repository import RepositoryTools


class _NewTaskContextBuilder(RequestContextBuilder):
    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        if task_id is not None:
            raise UnsupportedOperationError(message="Send each requirement as a new task.")
        return RequestContext(call_context=context, request=params, context_id=context_id)


def create_app(
    repository: RepositoryTools | GitHubRepository,
    *,
    advertised_url: str,
    max_iterations: int = 15,
) -> FastAPI:
    if max_iterations < 1:
        raise ValueError("max_iterations must be positive")

    async def analyze(requirement: Requirement) -> AnalysisResult:
        return await analyze_requirement(requirement, repository, max_iterations)

    card = create_agent_card(advertised_url)
    handler = DefaultRequestHandler(
        agent_executor=PreFlightAgentExecutor(analyze),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        request_context_builder=_NewTaskContextBuilder(),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await handler.aclose()

    app = FastAPI(title=card.name, lifespan=lifespan)
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"),
    )
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreFlight A2A 1.0 server")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--repo", type=Path, help="Authorized local repository root")
    destination.add_argument(
        "--github-repo", metavar="OWNER/REPO", help="Authorized GitHub repository"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s)")
    parser.add_argument("--port", type=int, default=9999, help="Bind port (default: %(default)s)")
    parser.add_argument(
        "--advertised-url", help="Public JSON-RPC URL (default: loopback with bind port)"
    )
    parser.add_argument(
        "--max-iterations", type=int, default=15, help="Investigation turns (default: %(default)s)"
    )
    args = parser.parse_args(argv)
    if args.max_iterations < 1:
        parser.error("--max-iterations must be positive")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    advertised_url = args.advertised_url or f"http://127.0.0.1:{args.port}/"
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

    load_dotenv()
    app = create_app(repository, advertised_url=advertised_url, max_iterations=args.max_iterations)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0
