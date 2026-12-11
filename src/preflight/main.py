import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from dotenv import load_dotenv

from preflight.agent.models import ToolExecutionEvent
from preflight.llm import LLMError
from preflight.mcp import MCPSetupError
from preflight.mcp.github import GitHubRepository
from preflight.models import Requirement
from preflight.runtime import analyze_requirement
from preflight.tools.registry import TOOL_NAME
from preflight.tools.repository import RepositoryTools


def _trace_tool(event: ToolExecutionEvent) -> None:
    print(json.dumps(asdict(event)), file=sys.stderr)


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
            analyze_requirement(
                requirement,
                repository,
                args.max_iterations,
                mcp_stdio=mcp_stdio,
                trace=_trace_tool if args.trace_tools else None,
            )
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
