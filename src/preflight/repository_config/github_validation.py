"""Verify a new repository credential without exposing it to analysis or logs."""

import asyncio
import json
import re
from time import monotonic
from typing import cast

import httpx2

from preflight.diagnostics import elapsed_ms, event
from preflight.mcp import MCPSetupError
from preflight.mcp.connection import sanitized_sdk_logging
from preflight.mcp.github import GitHubRepository, probe_github_tools
from preflight.repository_config.encryption import CredentialPlaintext
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry

_REST_BASE = "https://api.github.com"
_REST_SECONDS = 4.0
_MCP_SECONDS = 9.0
_MAX_JSON_BYTES = 65_536
_FINE_GRAINED_PAT = re.compile(r"github_pat_[A-Za-z0-9_]{20,255}")
_STAGE_EVENT = "forge.repository_validation.stage"


class GitHubConnectionError(ValueError):
    """A fixed, administrator-facing connection validation error."""


async def _read_github(client: httpx2.AsyncClient, path: str) -> dict[str, object]:
    body = bytearray()
    async with client.stream("GET", _REST_BASE + path) as response:
        if response.status_code == 401:
            raise GitHubConnectionError("GitHub rejected the PAT. Check whether it has expired.")
        if response.status_code in (403, 404):
            raise GitHubConnectionError(
                "GitHub denied access. Check the selected repository and any organization approval."
            )
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity").lower() != "identity"
        ):
            raise GitHubConnectionError("GitHub did not return repository access information.")
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > _MAX_JSON_BYTES:
                raise GitHubConnectionError("GitHub returned an unexpected response.")
            body.extend(chunk)
    parsed: object = json.loads(body)
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}


async def validate_github_connection(
    repository: GitHubRepository, credential: CredentialPlaintext
) -> None:
    if not _FINE_GRAINED_PAT.fullmatch(credential.reveal()):
        raise GitHubConnectionError("Enter a fine-grained GitHub PAT beginning with github_pat_.")
    slug = f"{repository.owner}/{repository.repo}"
    stage = "rest_identity"
    started = monotonic()
    try:
        with sanitized_sdk_logging():
            async with (
                asyncio.timeout(_REST_SECONDS),
                httpx2.AsyncClient(
                    timeout=_REST_SECONDS,
                    follow_redirects=False,
                    trust_env=False,
                    headers={
                        "Authorization": f"Bearer {credential.reveal()}",
                        "Accept": "application/vnd.github+json",
                        "Accept-Encoding": "identity",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                ) as client,
            ):
                # Public repository metadata alone can succeed without an authenticated user.
                identity = await _read_github(client, "/user")
                account = identity.get("id")
                if type(account) is not int or account <= 0:
                    raise GitHubConnectionError(
                        "GitHub could not confirm the repository and PAT identity."
                    )
                event(_STAGE_EVENT, stage=stage, outcome="ok", elapsed_ms=elapsed_ms(started))
                stage, started = "rest_repository", monotonic()
                metadata = await _read_github(client, f"/repos/{slug}")
                full_name = metadata.get("full_name")
                if not isinstance(full_name, str) or full_name.lower() != slug.lower():
                    raise GitHubConnectionError(
                        "GitHub could not confirm the repository and PAT identity."
                    )
    except GitHubConnectionError:
        event(_STAGE_EVENT, stage=stage, outcome="rejected", elapsed_ms=elapsed_ms(started))
        raise
    except (httpx2.TimeoutException, TimeoutError):
        event(_STAGE_EVENT, stage=stage, outcome="timeout", elapsed_ms=elapsed_ms(started))
    except (httpx2.HTTPError, ValueError, RecursionError):
        event(_STAGE_EVENT, stage=stage, outcome="failed", elapsed_ms=elapsed_ms(started))
    else:
        event(_STAGE_EVENT, stage=stage, outcome="ok", elapsed_ms=elapsed_ms(started))
        await _verify_mcp_tools(repository, credential)
        return
    raise GitHubConnectionError("GitHub did not respond in time or returned an invalid response.")


async def _verify_mcp_tools(repository: GitHubRepository, credential: CredentialPlaintext) -> None:
    registry = ToolRegistry()
    executor = ToolExecutor(registry)
    stage, started = "mcp_initialize", monotonic()

    def report(outcome: str) -> None:
        event(_STAGE_EVENT, stage=stage, outcome=outcome, elapsed_ms=elapsed_ms(started))

    def advance(next_stage: str) -> None:
        nonlocal stage, started
        report("ok")
        stage, started = next_stage, monotonic()

    verified = False
    try:
        async with (
            asyncio.timeout(_MCP_SECONDS) as deadline,
            probe_github_tools(
                registry, repository, credential, on_initialized=lambda: advance("mcp_discovery")
            ),
        ):
            try:
                advance("get_file_contents")
                contents = await executor.execute(
                    "github__get_file_contents",
                    json.dumps({"owner": repository.owner, "repo": repository.repo, "path": "/"}),
                )
                if not contents.success:
                    report(contents.error.code if contents.error else "failed")
                else:
                    advance("search_code")
                    search = await executor.execute(
                        "github__search_code", json.dumps({"query": "readme", "perPage": 1})
                    )
                    if (
                        search.success
                        and isinstance(search.data, str)
                        and search.data in ("hits", "no_hits", "incomplete")
                    ):
                        report(search.data)
                        verified = True
                    else:
                        report(search.error.code if search.error else "failed")
            finally:
                # Completed probes must not be invalidated by the bounded MCP cleanup.
                if not deadline.expired():
                    deadline.reschedule(None)
    except TimeoutError:
        report("timeout")
    except MCPSetupError:
        report("setup_failed")
    if verified:
        return
    raise GitHubConnectionError(
        "GitHub MCP could not read and search this repository. Check Contents read access, "
        "the repository's default branch and GitHub availability."
    )
