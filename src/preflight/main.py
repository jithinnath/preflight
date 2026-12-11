import argparse
import asyncio
import json
import sys
from contextlib import AsyncExitStack
from dataclasses import asdict
from pathlib import Path

from dotenv import load_dotenv

from preflight.agent.models import ToolExecutionEvent
from preflight.agent.runner import AgentRunner
from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient, LLMError
from preflight.mcp import MCPSetupError
from preflight.mcp.github import GitHubRepository, connect_github_tools
from preflight.mcp.stdio import connect_stdio_tools
from preflight.models import AnalysisResult, Requirement
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import TOOL_NAME, ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools


def _trace_tool(event: ToolExecutionEvent) -> None:
    print(json.dumps(asdict(event)), file=sys.stderr)


async def _analyze(
    requirement: Requirement,
    repository: RepositoryTools | GitHubRepository,
    max_iterations: int,
    mcp_stdio: tuple[str, Path] | None,
    trace_tools: bool,
) -> AnalysisResult:
    async with AsyncExitStack() as stack:
        registry = ToolRegistry()
        repository_context = ""
        if isinstance(repository, GitHubRepository):
            await stack.enter_async_context(connect_github_tools(registry, repository))
            repository_context = (
                f"\nThe selected GitHub repository is {repository.owner}/{repository.repo}. "
                f"Use owner={repository.owner} and repo={repository.repo} with "
                "github__get_file_contents. Use path=/ to list the root. "
                "For github__search_code, use simple terms joined by spaces. "
                "The application adds the repository scope."
            )
        else:
            register_repository_tools(registry, repository)
        llm = LLMClient()
        stack.push_async_callback(llm.aclose)
        if mcp_stdio is not None:
            await stack.enter_async_context(connect_stdio_tools(registry, *mcp_stdio))
        agent = AgentRunner(
            llm,
            registry,
            ToolExecutor(registry),
            max_iterations,
            trace=_trace_tool if trace_tools else None,
        )
        return await RequirementAnalyzer(llm, agent).analyze(
            requirement, repository_context=repository_context
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PreFlight - Repository-aware requirement analysis"
    )
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--repo", type=Path, help="Local repository root (default: .)")
    destination.add_argument(
        "--github-repo", metavar="OWNER/REPO", help="Inspect a GitHub repository"
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=15,
        help="Maximum investigation inference turns (default: %(default)s)",
    )
    parser.add_argument(
        "--mcp-stdio",
        nargs=2,
        metavar=("NAME", "PYTHON_SCRIPT"),
        help="Enable tools from one trusted local Python MCP server over stdio",
    )
    parser.add_argument(
        "--trace-tools", action="store_true", help="Write sanitized tool execution events to stderr"
    )
    args = parser.parse_args(argv)
    mcp_stdio = None
    if args.mcp_stdio is not None:
        name, script = args.mcp_stdio
        if not TOOL_NAME.fullmatch(name) or len(name) > 61:
            parser.error("--mcp-stdio NAME must match [A-Za-z0-9_-]{1,61}")
        mcp_stdio = (name, Path(script))
    if args.max_iterations < 1:
        parser.error("--max-iterations must be positive")

    repository: RepositoryTools | GitHubRepository
    if args.github_repo is not None:
        if mcp_stdio is not None:
            parser.error("--mcp-stdio cannot be combined with --github-repo")
        try:
            repository = GitHubRepository.parse(args.github_repo)
        except ValueError:
            parser.error("--github-repo must use owner/repo format")
    else:
        try:
            repository = RepositoryTools(args.repo or Path("."))
        except (OSError, RuntimeError, ValueError):
            print("Error: Invalid repository directory.", file=sys.stderr)
            return 1

    try:
        if sys.stdin.isatty():
            print("Enter requirement: ", end="", file=sys.stderr, flush=True)
            description = input()
        else:
            description = sys.stdin.read()

        if not description.strip():
            print("Error: Enter a non-blank requirement.", file=sys.stderr)
            return 1
        requirement = Requirement(description=description)

        load_dotenv()
        result = asyncio.run(
            _analyze(requirement, repository, args.max_iterations, mcp_stdio, args.trace_tools)
        )
    except EOFError:
        print("Error: No requirement was provided.", file=sys.stderr)
        return 1
    except (LLMError, MCPSetupError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except OSError:
        print("Error: Could not read local input or configuration.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nError: Interrupted.", file=sys.stderr)
        return 130

    print(result.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
