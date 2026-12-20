import json
import os
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import TypeGuard, cast

from mcp.types import CallToolResult, EmbeddedResource, TextContent, TextResourceContents
from mcp.types import Tool as MCPTool

from preflight.mcp import MCPSetupError
from preflight.mcp.connection import sanitize_discovery_errors
from preflight.mcp.http import connect_http
from preflight.mcp.tools import MAX_RESULT_BYTES, register_mcp_tools
from preflight.repository_config.encryption import CredentialPlaintext
from preflight.tools.models import JSONValue, ToolArguments, ToolHandler, ToolPurpose, ToolResult
from preflight.tools.registry import ToolRegistry

GITHUB_MCP_ENDPOINT = "https://api.githubcopilot.com/mcp/"
_REPOSITORY = re.compile(r"([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)/([a-zA-Z0-9_.-]{1,100})")
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_FILE_ARGUMENTS = frozenset({"owner", "repo", "fields", "path", "sha", "ref"})
_SEARCH_ARGUMENTS = frozenset({"query", "fields", "order", "page", "perPage", "sort"})
_ALLOWED_TOOLS = frozenset({"get_file_contents", "search_code"})
_SEARCH_TERM = r'(?:"[A-Za-z0-9_. -]+"|[A-Za-z]+:[A-Za-z0-9_./-]+|[A-Za-z0-9_][A-Za-z0-9_.-]*)'
_SEARCH_QUERY = re.compile(rf"{_SEARCH_TERM}(?: +{_SEARCH_TERM})*")
_SEARCH_FILTERS = frozenset({"language", "path", "filename", "extension", "in", "is"})
_PATH_FILTER = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_DOWNLOAD_STATUS = re.compile(
    r"successfully downloaded (?:[a-z]+ )?file(?: \(SHA: [a-f0-9]+\))?", re.I
)


@dataclass(frozen=True, slots=True)
class EnvironmentGitHubAuth:
    """Use the operator's GitHub environment configuration."""


@dataclass(frozen=True, slots=True)
class ExplicitGitHubAuth:
    """Use a credential supplied for this run."""

    credential: CredentialPlaintext = field(repr=False)


type GitHubAuthentication = EnvironmentGitHubAuth | ExplicitGitHubAuth
ENVIRONMENT_GITHUB_AUTH = EnvironmentGitHubAuth()


@dataclass(frozen=True)
class GitHubRepository:
    owner: str
    repo: str

    def __post_init__(self) -> None:
        if not _REPOSITORY.fullmatch(f"{self.owner}/{self.repo}") or self.repo in {".", ".."}:
            raise ValueError("Expected a GitHub repository in owner/repo format")

    @classmethod
    def parse(cls, value: str) -> "GitHubRepository":
        owner, _, repo = value.partition("/")
        return cls(owner, repo)

    def scope_search(self, query: str) -> str | None:
        """Accept a small conjunction grammar before adding our single repo qualifier."""
        if len(query) > 256 or not _SEARCH_QUERY.fullmatch(query.strip(" ")):
            return None
        scope = f"{self.owner}/{self.repo}"
        terms: list[str] = []
        saw_repository = False
        for term in re.findall(_SEARCH_TERM, query):
            qualifier, colon, value = term.partition(":")
            if not colon:
                if term.upper() in {"AND", "OR", "NOT"} or not term.strip('" '):
                    return None
                terms.append(term)
            elif qualifier.lower() == "repo":
                if saw_repository or value.lower() != scope.lower():
                    return None
                saw_repository = True
            elif qualifier.lower() in _SEARCH_FILTERS:
                if qualifier.lower() == "path" and (
                    not _PATH_FILTER.fullmatch(value) or {".", ".."}.intersection(value.split("/"))
                ):
                    return None
                terms.append(f"{qualifier.lower()}:{value}")
            else:
                return None
        scoped = " ".join([f"repo:{scope}", *terms])
        return scoped if len(scoped) <= 256 else None

    def authorize(self, name: str, arguments: ToolArguments) -> ToolArguments | None:
        if name == "search_code" and arguments.keys() <= _SEARCH_ARGUMENTS:
            query = arguments.get("query")
            if (
                isinstance(query, str)
                and _valid_search_arguments(arguments)
                and (scoped := self.scope_search(query)) is not None
            ):
                return {**arguments, "query": scoped}
        if name == "get_file_contents" and arguments.keys() <= _FILE_ARGUMENTS:
            owner, repo = arguments.get("owner"), arguments.get("repo")
            if (
                isinstance(owner, str)
                and isinstance(repo, str)
                and owner.isascii()
                and repo.isascii()
                and owner.lower() == self.owner.lower()
                and repo.lower() == self.repo.lower()
                and _valid_file_arguments(arguments)
            ):
                return {**arguments, "owner": self.owner, "repo": self.repo}
        return None


def _valid_search_arguments(arguments: ToolArguments) -> bool:
    for key in ("page", "perPage"):
        if key in arguments:
            value = arguments[key]
            if type(value) is not int and not (isinstance(value, float) and value.is_integer()):
                return False
    return "sort" not in arguments or arguments["sort"] == "indexed"


def _has_search_hits(data: JSONValue) -> bool:
    return isinstance(data, dict) and isinstance(data.get("items"), list) and bool(data["items"])


def _empty_search_page(data: JSONValue) -> bool:
    return (
        isinstance(data, dict)
        and data.get("items") == []
        and type(data.get("total_count")) is int
        and data["total_count"] == 0
        and type(data.get("incomplete_results")) is bool
    )


def _has_text_evidence(name: str, text: str) -> bool:
    text = text.strip()
    if not text or _DOWNLOAD_STATUS.fullmatch(text):
        return False
    # GitHub returns directory listings and search envelopes as JSON text.
    if text.startswith("[" if name == "get_file_contents" else "{"):
        try:
            parsed = cast(JSONValue, json.loads(text))
        except (ValueError, RecursionError):
            return True
        if name == "search_code":
            return _has_search_hits(parsed)
        if isinstance(parsed, list):
            return bool(parsed)
    return True


def _normalize_github_content(
    name: str, reply: CallToolResult, token: str | None, *, probe: bool = False
) -> ToolResult:
    serialized = reply.model_dump_json()
    if token is None or token in serialized:
        return ToolResult.failure("MCP_SENSITIVE_RESULT", "MCP response contained sensitive data")
    if probe and name == "search_code" and len(serialized.encode()) > MAX_RESULT_BYTES:
        return ToolResult.failure("MCP_RESULT_TOO_LARGE", "MCP response exceeded the size limit")

    texts: list[str] = []
    resources: list[dict[str, str | None]] = []
    unsupported = ToolResult.failure(
        "MCP_UNSUPPORTED_CONTENT", "GitHub MCP response had no supported repository content"
    )
    for item in reply.content:
        if isinstance(item, TextContent):
            texts.append(item.text)
        elif name == "get_file_contents" and isinstance(item, EmbeddedResource):
            resource = item.resource
            if not isinstance(resource, TextResourceContents) or not resource.text.strip():
                return unsupported
            # The ordinary text block often carries the blob SHA. The resource URI
            # identifies the repository, revision and path used for the read.
            resources.append(
                {"uri": str(resource.uri), "mime_type": resource.mime_type, "text": resource.text}
            )
        else:
            return unsupported
    if resources:
        return ToolResult(success=True, data={"metadata": texts, "resources": resources})
    if name == "search_code":
        data = cast(JSONValue, reply.structured_content)
        if probe:
            if data is None:
                if len(texts) != 1:
                    return unsupported
                try:
                    data = cast(JSONValue, json.loads(texts[0]))
                except (ValueError, RecursionError):
                    return unsupported
            # Verify that the scoped search was accepted. An incomplete page can
            # come back after GitHub's search deadline, even with no hits so far.
            if isinstance(data, dict) and (_has_search_hits(data) or _empty_search_page(data)):
                if data.get("incomplete_results") is True:
                    return ToolResult(success=True, data="incomplete")
                return ToolResult(success=True, data="hits" if data["items"] else "no_hits")
            return unsupported
        if data is not None:
            return ToolResult(success=True, data=data) if _has_search_hits(data) else unsupported
    if any(_has_text_evidence(name, text) for text in texts):
        return ToolResult(success=True, data="\n".join(texts))
    return unsupported


def _valid_file_arguments(arguments: ToolArguments) -> bool:
    path = arguments.get("path", "/")
    ref = arguments.get("ref", "")
    sha = arguments.get("sha", "")
    return (
        isinstance(path, str)
        and (not path or path.isprintable())
        and not set(path).intersection("\\%?#:")
        and not path.startswith("//")
        and not {".", ".."}.intersection(path.split("/"))
        and isinstance(ref, str)
        and re.fullmatch(r"[A-Za-z0-9_./-]*", ref) is not None
        and ".." not in ref
        and isinstance(sha, str)
        and (not sha or re.fullmatch(r"[a-fA-F0-9]{7,64}", sha) is not None)
    )


def _valid_token(token: object) -> TypeGuard[str]:
    return isinstance(token, str) and _TOKEN.fullmatch(token) is not None


def _read_token() -> str:
    token = os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not _valid_token(token):
        raise MCPSetupError("Set GITHUB_PERSONAL_ACCESS_TOKEN to a valid GitHub PAT.")
    if os.getenv("GITHUB_MCP_URL", GITHUB_MCP_ENDPOINT) != GITHUB_MCP_ENDPOINT:
        raise MCPSetupError("GITHUB_MCP_URL must match the official GitHub MCP endpoint.")
    return token


def _authentication_token(authentication: object) -> str:
    if isinstance(authentication, EnvironmentGitHubAuth):
        return _read_token()
    if isinstance(authentication, ExplicitGitHubAuth):
        # Validate the wrapper at the runtime boundary for untyped callers.
        credential = cast(object, authentication.credential)
        if isinstance(credential, CredentialPlaintext):
            token = credential.reveal()
            if _valid_token(token):
                return token
    raise MCPSetupError("Supply a valid explicit GitHub credential.")


def _without_file_routing_hints(tool: MCPTool) -> MCPTool:
    # The official schema marks owner/repo as routing hints. This connection uses
    # the legacy MCP handshake and sends these as validated tool arguments only.
    properties: object = tool.input_schema.get("properties")
    if tool.name != "get_file_contents" or not isinstance(properties, dict):
        return tool
    cleaned = cast(dict[str, object], properties).copy()
    for name in ("owner", "repo"):
        field = cleaned.get(name)
        if isinstance(field, dict):
            schema = cast(dict[str, object], field)
            if schema.get("x-mcp-header") == name:
                cleaned[name] = {
                    key: value for key, value in schema.items() if key != "x-mcp-header"
                }
    return tool.model_copy(update={"input_schema": {**tool.input_schema, "properties": cleaned}})


def connect_github_tools(
    registry: ToolRegistry,
    repository: GitHubRepository,
    *,
    authentication: GitHubAuthentication = ENVIRONMENT_GITHUB_AUTH,
) -> AbstractAsyncContextManager[None]:
    return _connect_github_tools(registry, repository, authentication=authentication, probe=False)


def probe_github_tools(
    registry: ToolRegistry,
    repository: GitHubRepository,
    credential: CredentialPlaintext,
    *,
    on_initialized: Callable[[], None] | None = None,
) -> AbstractAsyncContextManager[None]:
    return _connect_github_tools(
        registry,
        repository,
        authentication=ExplicitGitHubAuth(credential),
        probe=True,
        on_initialized=on_initialized,
    )


@asynccontextmanager
async def _connect_github_tools(
    registry: ToolRegistry,
    repository: GitHubRepository,
    *,
    authentication: GitHubAuthentication,
    probe: bool,
    on_initialized: Callable[[], None] | None = None,
) -> AsyncGenerator[None]:
    token: str | None = _authentication_token(authentication)
    del authentication
    headers = {
        "Authorization": f"Bearer {token}",
        "X-MCP-Toolsets": "repos",
        "X-MCP-Readonly": "true",
    }

    def select_tools(catalog: list[MCPTool]) -> list[MCPTool]:
        selected = [tool for tool in catalog if tool.name in _ALLOWED_TOOLS]
        if frozenset(tool.name for tool in selected) != _ALLOWED_TOOLS:
            raise MCPSetupError("GitHub MCP did not advertise both authorized repository tools.")
        active_token = token
        if active_token is None or any(active_token in tool.model_dump_json() for tool in selected):
            raise MCPSetupError("GitHub MCP tool metadata contained sensitive data.")
        return [_without_file_routing_hints(tool) for tool in selected]

    def wrap_handler(name: str, handler: ToolHandler) -> ToolHandler:
        async def execute(arguments: ToolArguments) -> ToolResult:
            authorized = repository.authorize(name, arguments)
            if authorized is None:
                return ToolResult.failure(
                    "GITHUB_REPOSITORY_SCOPE",
                    "Use the selected repository and a search with simple conjunctive terms.",
                )
            return await handler(authorized)

        return execute

    try:
        transport = (
            connect_http(GITHUB_MCP_ENDPOINT, headers, close_timeout=2.0)
            if probe
            else connect_http(GITHUB_MCP_ENDPOINT, headers)
        )
        async with transport as session:
            if on_initialized is not None:
                on_initialized()
            with sanitize_discovery_errors():
                await register_mcp_tools(
                    registry,
                    "github",
                    session,
                    select_tools=select_tools,
                    wrap_handler=wrap_handler,
                    normalize_content=lambda name, reply: _normalize_github_content(
                        name, reply, token, probe=probe
                    ),
                    purpose=ToolPurpose.REPOSITORY_EVIDENCE,
                )
            yield
    finally:
        headers.clear()
        token = None
