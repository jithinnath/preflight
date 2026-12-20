import asyncio
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from threading import Lock
from time import monotonic

from preflight.agent.models import ToolExecutionEvent
from preflight.agent.runner import AgentRunner, InvestigationWindow
from preflight.analyzer import RequirementAnalyzer
from preflight.diagnostics import elapsed_ms, event
from preflight.llm import LLMClient, LLMRequestError, finalization_timeout_seconds, llm_limit
from preflight.mcp.github import (
    ENVIRONMENT_GITHUB_AUTH,
    EnvironmentGitHubAuth,
    ExplicitGitHubAuth,
    GitHubAuthentication,
    GitHubRepository,
    connect_github_tools,
)
from preflight.mcp.stdio import connect_stdio_tools
from preflight.models import AnalysisFailure, AnalysisResult, Requirement
from preflight.repository_config.encryption import CredentialPlaintext
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools

_analysis_lock = Lock()
_active_analyses = 0


async def analyze_requirement(
    requirement: Requirement,
    repository: RepositoryTools | GitHubRepository,
    max_iterations: int,
    *,
    mcp_stdio: tuple[str, Path] | None = None,
    trace: Callable[[ToolExecutionEvent], None] | None = None,
    github_auth: GitHubAuthentication = ENVIRONMENT_GITHUB_AUTH,
) -> AnalysisResult:
    if not isinstance(repository, GitHubRepository) and not isinstance(
        github_auth, EnvironmentGitHubAuth
    ):
        raise ValueError("GitHub authentication requires a GitHub repository.")

    seconds = llm_limit("LLM_ANALYSIS_TIMEOUT_SECONDS", 180, 1, 600)
    finalization_seconds = finalization_timeout_seconds()
    max_requests = llm_limit("LLM_MAX_PRIMARY_REQUESTS", 16, 2, 64)
    max_concurrent = llm_limit("LLM_MAX_CONCURRENT_ANALYSES", 2, 1, 64)
    global _active_analyses
    with _analysis_lock:
        if _active_analyses >= max_concurrent:
            raise LLMRequestError(AnalysisFailure.ANALYSIS_BUSY)
        _active_analyses += 1

    started = monotonic()
    window = InvestigationWindow(
        asyncio.get_running_loop().time(), seconds, min(finalization_seconds, seconds / 2)
    )
    deadline = asyncio.timeout_at(window.deadline)
    try:
        async with deadline:
            return await _analyze(
                requirement,
                repository,
                min(max_iterations, max_requests - 1),
                mcp_stdio=mcp_stdio,
                trace=trace,
                github_auth=github_auth,
                window=window,
            )
    except TimeoutError:
        if not deadline.expired():
            raise
    finally:
        with _analysis_lock:
            _active_analyses -= 1
    event("analysis.deadline_exceeded", level=logging.WARNING, elapsed_ms=elapsed_ms(started))
    raise LLMRequestError(AnalysisFailure.ANALYSIS_TIMEOUT)


async def _analyze(
    requirement: Requirement,
    repository: RepositoryTools | GitHubRepository,
    max_iterations: int,
    *,
    mcp_stdio: tuple[str, Path] | None,
    trace: Callable[[ToolExecutionEvent], None] | None,
    github_auth: GitHubAuthentication,
    window: InvestigationWindow,
) -> AnalysisResult:
    async with AsyncExitStack() as stack:
        registry = ToolRegistry()
        repository_context = ""
        if isinstance(repository, GitHubRepository):
            await stack.enter_async_context(
                connect_github_tools(registry, repository, authentication=github_auth)
            )
            repository_context = (
                f"\nThe selected GitHub repository is {repository.owner}/{repository.repo}. "
                f"Use owner={repository.owner} and repo={repository.repo} with "
                "github__get_file_contents. Use path=/ to list the root. "
                "For github__search_code, use simple terms joined by spaces. "
                "The application adds the repository scope."
            )
        else:
            register_repository_tools(registry, repository)
        llm = LLMClient(deadline=window.deadline)
        stack.push_async_callback(llm.aclose)
        if mcp_stdio is not None:
            await stack.enter_async_context(connect_stdio_tools(registry, *mcp_stdio))
        agent = AgentRunner(
            llm,
            registry,
            ToolExecutor(registry),
            max_iterations,
            trace=trace,
            window=window,
        )
        return await RequirementAnalyzer(llm, agent).analyze(
            requirement, repository_context=repository_context
        )


async def analyze_managed_requirement(
    requirement: Requirement,
    repository: GitHubRepository,
    max_iterations: int,
    *,
    credential: CredentialPlaintext,
    trace: Callable[[ToolExecutionEvent], None] | None = None,
) -> AnalysisResult:
    """Run analysis for a trusted caller with an already resolved credential."""
    return await analyze_requirement(
        requirement,
        repository,
        max_iterations,
        github_auth=ExplicitGitHubAuth(credential),
        trace=trace,
    )
