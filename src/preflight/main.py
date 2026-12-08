import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from preflight.agent.runner import AgentRunner
from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient, LLMError
from preflight.models import Requirement
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PreFlight - Repository-aware requirement analysis"
    )
    parser.add_argument("--repo", type=Path, default=".", help="Repository root directory")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=15,
        help="Maximum investigation inference turns (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.max_iterations < 1:
        parser.error("--max-iterations must be positive")

    try:
        repository = RepositoryTools(args.repo)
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
        llm = LLMClient()
        registry = ToolRegistry()
        register_repository_tools(registry, repository)
        agent = AgentRunner(llm, registry, ToolExecutor(registry), args.max_iterations)
        result = RequirementAnalyzer(llm, agent).analyze(requirement)
    except EOFError:
        print("Error: No requirement was provided.", file=sys.stderr)
        return 1
    except LLMError as error:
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
