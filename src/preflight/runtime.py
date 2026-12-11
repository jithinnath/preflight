from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path

from preflight.agent.models import ToolExecutionEvent
from preflight.agent.runner import AgentRunner
from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient
from preflight.mcp.github import GitHubRepository, connect_github_tools
from preflight.mcp.stdio import connect_stdio_tools
from preflight.models import AnalysisResult, Requirement
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools


async def analyze_requirement(
    requirement: Requirement,
    repository: RepositoryTools | GitHubRepository,
    max_iterations: int,
    *,
    mcp_stdio: tuple[str, Path] | None = None,
    trace: Callable[[ToolExecutionEvent], None] | None = None,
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
            trace=trace,
        )
        return await RequirementAnalyzer(llm, agent).analyze(
            requirement, repository_context=repository_context
        )
