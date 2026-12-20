import asyncio
import io
import json
import logging
import signal
import traceback
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from pickle import dumps
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from httpx2 import (
    AsyncByteStream,
    AsyncClient,
    ByteStream,
    ConnectError,
    MockTransport,
    ReadError,
    Response,
)
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageFunctionToolCall
from openai.types.chat.chat_completion_message_function_tool_call import Function

from preflight import runtime
from preflight.main import main
from preflight.mcp import MCPSetupError, connection
from preflight.mcp import http as mcp_http
from preflight.mcp.github import (
    GITHUB_MCP_ENDPOINT,
    ExplicitGitHubAuth,
    GitHubAuthentication,
    GitHubRepository,
    connect_github_tools,
)
from preflight.models import Requirement, RequirementAnalysis
from preflight.repository_config.encryption import CredentialPlaintext
from preflight.repository_config.github_validation import (
    GitHubConnectionError,
    validate_github_connection,
)
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools

PAT = "github_pat_mock_only_credential"
EXPLICIT_PAT = "synthetic_explicit_pat"
REPO = GitHubRepository.parse("Owner/Example")
RECORDING = json.loads((Path(__file__).parent / "fixtures/github_mcp_recording.json").read_text())
FILE = RECORDING["tools"]["get_file_contents"]
SEARCH = RECORDING["tools"]["search_code"]
RECORDED_FILE = RECORDING["file_reply"]
FILE_ARGS = '{"owner":"owner","repo":"example","path":"README.md"}'


class MockGitHub:
    def __init__(self, token=PAT, session_id="test-session"):
        self.token = token
        self.session_id = session_id
        self.requests = []
        self.clients = []
        self.tools = [
            FILE,
            SEARCH,
            {"name": "push_files", "inputSchema": {"type": "object", "not": {}}},
        ]
        self.result = {"content": [{"type": "text", "text": "Repository README"}]}
        self.overrides = {}

    def client(self, **kwargs):
        assert kwargs["max_redirects"] == 0
        assert kwargs["trust_env"] is False
        client = AsyncClient(transport=MockTransport(self.handle), **kwargs)
        self.clients.append(client)
        return client

    @property
    def calls(self):
        return [body["params"] for _, body in self.requests if body.get("method") == "tools/call"]

    async def handle(self, request):
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request, body))
        assert str(request.url) == GITHUB_MCP_ENDPOINT
        assert request.headers["Authorization"] == f"Bearer {self.token}"
        assert request.headers["X-MCP-Toolsets"] == "repos"
        assert request.headers["X-MCP-Readonly"] == "true"
        method = body.get("method", request.method)
        if method != "initialize":
            assert request.headers["Mcp-Session-Id"] == self.session_id
        if method in self.overrides:
            return await self.overrides[method](body)
        match method:
            case "initialize":
                return self.reply(
                    body,
                    result={
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-github", "version": "1"},
                    },
                    headers={"Mcp-Session-Id": self.session_id},
                )
            case "notifications/initialized":
                return Response(202)
            case "DELETE":
                assert request.headers["MCP-Protocol-Version"] == "2025-11-25"
                return Response(204)
            case "GET":
                return Response(405)
            case "tools/list":
                if body.get("params", {}).get("cursor") == "next":
                    return self.reply(body, result={"tools": self.tools[1:]})
                return self.reply(body, result={"tools": self.tools[:1], "nextCursor": "next"})
            case "tools/call":
                return self.reply(body, result=self.result)
            case _:
                raise AssertionError(method)

    @staticmethod
    def reply(body, *, headers=None, **payload):
        return Response(200, headers=headers, json={"jsonrpc": "2.0", "id": body["id"], **payload})


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", PAT)
    monkeypatch.delenv("GITHUB_MCP_URL", raising=False)
    wire = MockGitHub()
    monkeypatch.setattr("preflight.mcp.http.AsyncClient", wire.client)
    return wire


@pytest.mark.anyio
async def test_http_discovers_bounded_catalog_and_dispatches_only_scoped_tools(github):
    registry = ToolRegistry()
    async with connect_github_tools(registry, REPO):
        assert len(github.clients) == 1 and not github.clients[0].is_closed
        definitions = {
            item["function"]["name"]: item["function"] for item in registry.get_definitions()
        }
        assert set(definitions) == {"github__get_file_contents", "github__search_code"}
        file_tool = definitions["github__get_file_contents"]
        assert file_tool.get("description") == FILE["description"]
        schema = FILE["inputSchema"]
        properties = {
            name: {key: value for key, value in field.items() if key != "x-mcp-header"}
            for name, field in schema["properties"].items()
        }
        assert file_tool.get("parameters") == {**schema, "properties": properties}
        assert definitions["github__search_code"].get("parameters") == SEARCH["inputSchema"]

        executor = ToolExecutor(registry)
        denied = await executor.execute("github__push_files", "{}")
        assert denied.error and denied.error.code == "UNKNOWN_TOOL"
        denied = await executor.execute(
            "github__get_file_contents", '{"owner":"other","repo":"Example"}'
        )
        assert denied.error and denied.error.code == "GITHUB_REPOSITORY_SCOPE"
        denied = await executor.execute(
            "github__get_file_contents",
            '{"owner":"Owner","repo":"Example","url":"https://example.invalid"}',
        )
        assert denied.error and denied.error.code == "GITHUB_REPOSITORY_SCOPE"
        assert github.calls == []

        assert (
            await executor.execute("github__get_file_contents", FILE_ARGS)
        ).data == "Repository README"
        assert (
            await executor.execute("github__search_code", '{"query":"symbol path:src","perPage":5}')
        ).success
        assert github.calls == [
            {
                "name": "get_file_contents",
                "arguments": {"owner": "Owner", "repo": "Example", "path": "README.md"},
            },
            {
                "name": "search_code",
                "arguments": {"query": "repo:Owner/Example symbol path:src", "perPage": 5},
            },
        ]
        assert all(request.method != "DELETE" for request, _ in github.requests)

    assert github.clients[0].is_closed
    assert github.requests[-1][0].method == "DELETE"
    assert github.requests[-1][0].headers["Mcp-Session-Id"] == "test-session"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://api.githubcopilot.com/mcp/",
        "https://api.githubcopilot.com.evil.test/mcp/",
        "https://api.githubcopilot.com@evil.test/mcp/",
        "https://u@api.githubcopilot.com/mcp/",
        "https://api.githubcopilot.com:8443/mcp/",
        "https://api.githubcopilot.com/mcp/?q=x",
        "https://api.githubcopilot.com/mcp/#x",
        "https://api.githubcopilot.com/mcp/other",
        "https://api.githubcopilot.com/mcp/%2e%2e/",
        " https://api.githubcopilot.com/mcp/",
    ],
)
@pytest.mark.anyio
async def test_unsafe_endpoint_rejected_before_creating_http_client(github, monkeypatch, url):
    monkeypatch.setenv("GITHUB_MCP_URL", url)
    with pytest.raises(MCPSetupError, match="GITHUB_MCP_URL"):
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("unsafe endpoint accepted")
    assert github.clients == []


@pytest.mark.parametrize("token", [None, "", "has space", "a\r\nb", "a:b", "\u212a"])
@pytest.mark.anyio
async def test_invalid_auth_fails_before_connecting(github, monkeypatch, token):
    if token is None:
        monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN")
    else:
        monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", token)
    with pytest.raises(MCPSetupError, match="GITHUB_PERSONAL_ACCESS_TOKEN"):
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("invalid credential accepted")
    assert github.clients == []


@pytest.fixture
def forbid_operator_auth(monkeypatch):
    loader = Mock(side_effect=AssertionError("operator credential loader called"))
    monkeypatch.setattr("preflight.mcp.github._read_token", loader)
    yield
    loader.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("operator_pat", [None, PAT])
async def test_explicit_auth_ignores_operator_environment(
    monkeypatch, caplog, forbid_operator_auth, operator_pat
):
    if operator_pat is None:
        monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", operator_pat)
    monkeypatch.setenv("GITHUB_MCP_URL", "https://untrusted.invalid/mcp/")
    wire = MockGitHub(EXPLICIT_PAT)
    monkeypatch.setattr(mcp_http, "AsyncClient", wire.client)
    auth = ExplicitGitHubAuth(CredentialPlaintext(EXPLICIT_PAT))

    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG):
        async with connect_github_tools(registry, REPO, authentication=auth):
            executor = ToolExecutor(registry)
            denied = await executor.execute(
                "github__get_file_contents", '{"owner":"other","repo":"Example"}'
            )
            assert denied.error and denied.error.code == "GITHUB_REPOSITORY_SCOPE"
            assert wire.calls == []
            assert (
                await executor.execute("github__get_file_contents", FILE_ARGS)
            ).data == "Repository README"
            wire.result = {"content": [{"type": "text", "text": EXPLICIT_PAT}]}
            filtered = await executor.execute("github__get_file_contents", FILE_ARGS)
            assert filtered.error and filtered.error.code == "MCP_SENSITIVE_RESULT"
            assert EXPLICIT_PAT not in filtered.model_dump_json()

    assert wire.clients[0].is_closed
    assert EXPLICIT_PAT not in repr((auth, wire.requests, wire.clients, registry.get_definitions()))
    assert EXPLICIT_PAT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("value", [None, "", "contains spaces", "header\r\ninjection", "é", 17])
async def test_managed_runtime_fails_closed(github, monkeypatch, forbid_operator_auth, value):
    llm = Mock()
    monkeypatch.setattr(runtime, "LLMClient", llm)
    credential = None if value is None else CredentialPlaintext(value)
    with pytest.raises(MCPSetupError, match=r"^Supply a valid explicit GitHub credential\.$"):
        await runtime.analyze_managed_requirement(
            Requirement(description="Inspect README"),
            REPO,
            1,
            credential=cast(CredentialPlaintext, credential),
        )
    assert github.clients == []
    llm.assert_not_called()


@pytest.mark.anyio
async def test_missing_authentication_source_does_not_load_operator_pat(
    github, forbid_operator_auth
):
    with pytest.raises(MCPSetupError, match="Supply a valid explicit GitHub credential"):
        async with connect_github_tools(
            ToolRegistry(), REPO, authentication=cast(GitHubAuthentication, None)
        ):
            pytest.fail("connected without an authentication source")
    assert github.clients == []


@pytest.mark.anyio
async def test_explicit_auth_rejected_for_local_repository(tmp_path, github, monkeypatch):
    llm = Mock()
    monkeypatch.setattr(runtime, "LLMClient", llm)
    with pytest.raises(ValueError, match="GitHub authentication requires a GitHub repository"):
        await runtime.analyze_requirement(
            Requirement(description="Inspect README"),
            RepositoryTools(tmp_path),
            1,
            github_auth=ExplicitGitHubAuth(CredentialPlaintext(EXPLICIT_PAT)),
        )
    assert github.clients == []
    llm.assert_not_called()


def test_explicit_auth_does_not_serialize_credential():
    auth = ExplicitGitHubAuth(CredentialPlaintext(EXPLICIT_PAT))
    assert EXPLICIT_PAT not in repr(auth) + repr(auth.credential)
    for serialize in (asdict, dumps):
        with pytest.raises(TypeError, match="Credential plaintext cannot be serialized") as caught:
            serialize(auth)
        assert EXPLICIT_PAT not in repr(caught.value)


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_first", [False, True], ids=["failure", "cancellation"])
async def test_concurrent_managed_runs_isolate_credentials_and_sessions(
    github, monkeypatch, analysis_payload, forbid_operator_auth, cancel_first
):
    first = MockGitHub(EXPLICIT_PAT, "first-session")
    second = MockGitHub("synthetic_second_pat", "second-session")
    repositories = {first: REPO, second: GitHubRepository.parse("Another/Project")}
    wires = {f"Bearer {wire.token}": wire for wire in repositories}
    monkeypatch.setattr(
        mcp_http,
        "AsyncClient",
        lambda **kwargs: wires[kwargs["headers"]["Authorization"]].client(**kwargs),
    )
    finalizing = {wire: asyncio.Event() for wire in repositories}
    release = {wire: asyncio.Event() for wire in repositories}
    registries = {}
    models = {}

    def wire_for_task():
        task = asyncio.current_task()
        assert task is not None
        return next(wire for wire in repositories if wire.session_id == task.get_name())

    def registry_for_run():
        registry = ToolRegistry()
        registries[wire_for_task()] = registry
        return registry

    def model_for_run(*, deadline):
        wire = wire_for_task()
        repo = repositories[wire]
        wire.result = {"content": [{"type": "text", "text": f"README for {repo.repo}"}]}

        async def complete(*, messages, tools, finalization_reserve):
            assert f"{repo.owner}/{repo.repo}" in messages[0]["content"]
            assert all(other.token not in repr((messages, tools)) for other in repositories)
            return ChatCompletionMessage(
                role="assistant",
                tool_calls=[
                    ChatCompletionMessageFunctionToolCall(
                        id="repo",
                        type="function",
                        function=Function(
                            name="github__get_file_contents",
                            arguments=json.dumps({"owner": repo.owner, "repo": repo.repo}),
                        ),
                    )
                ],
            )

        async def generate(messages, _schema):
            assert f"README for {repo.repo}" in repr(messages)
            assert all(other.token not in repr(messages) for other in repositories)
            assert not wire.clients[0].is_closed
            assert all(request.method != "DELETE" for request, _ in wire.requests)
            finalizing[wire].set()
            await release[wire].wait()
            assert not wire.clients[0].is_closed
            if wire is first:
                raise RuntimeError("Synthetic finalization failure")
            return RequirementAnalysis.model_validate(analysis_payload)

        model = Mock(complete=complete, generate=generate, aclose=AsyncMock())
        models[wire] = model
        return model

    monkeypatch.setattr(runtime, "ToolRegistry", registry_for_run)
    monkeypatch.setattr(runtime, "LLMClient", model_for_run)
    tasks = {
        wire: asyncio.create_task(
            runtime.analyze_managed_requirement(
                Requirement(description="Inspect README"),
                repo,
                1,
                credential=CredentialPlaintext(wire.token),
            ),
            name=wire.session_id,
        )
        for wire, repo in repositories.items()
    }
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(event.wait() for event in finalizing.values()))
            assert registries[first] is not registries[second]
            assert first.clients[0] is not second.clients[0]
            for wire, repo in repositories.items():
                assert wire.calls == [
                    {
                        "name": "get_file_contents",
                        "arguments": {"owner": repo.owner, "repo": repo.repo},
                    }
                ]

            if cancel_first:
                tasks[first].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[first]
            else:
                release[first].set()
                with pytest.raises(RuntimeError, match="Synthetic finalization failure"):
                    await tasks[first]
            assert first.clients[0].is_closed and not second.clients[0].is_closed
            assert not tasks[second].done()

            release[second].set()
            result = await tasks[second]
            assert result.repository_evidence_status == "available"
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)

    assert github.clients == []
    for wire in repositories:
        assert wire.clients[0].is_closed
        assert "authorization" not in wire.clients[0].headers
        assert (wire.requests[-1][0].method == "DELETE") == (not cancel_first or wire is second)
        models[wire].aclose.assert_awaited_once()


@pytest.mark.parametrize(
    "target",
    [
        "",
        "Owner",
        "Owner/",
        "/Example",
        "https://github.com/Owner/Example",
        "Owner/Example/extra",
        "Owner/..",
        "Owner/.",
        " Owner/Example",
        "Owner/Example.git?foo=1",
        "\u212a/Repo",
        "-Owner/Repo",
        "Owner/" + "a" * 101,
    ],
)
def test_invalid_repository(target):
    with pytest.raises(ValueError, match="owner/repo"):
        GitHubRepository.parse(target)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("needle", "repo:Owner/Example needle"),
        (
            '  "exact phrase"  Language:Python  repo:owner/example  ',
            'repo:Owner/Example "exact phrase" language:Python',
        ),
        ("REPO:OWNER/EXAMPLE", "repo:Owner/Example"),
        (
            "filename:README.md in:file is:fork",
            "repo:Owner/Example filename:README.md in:file is:fork",
        ),
    ],
)
def test_conjunctive_search(query, expected):
    assert REPO.scope_search(query) == expected


@pytest.mark.parametrize(
    "query",
    [
        "",
        "needle repo:other/place",
        "needle repo:owner/example repo:owner/example",
        "needle org:Other",
        "needle user:owner",
        "needle RePo:other/place",
        "-repo:Owner/Example needle",
        'repo:"Owner/Example" needle',
        "needle repo: owner/example",
        "repo:Owner/Example OR needle",
        "needle or other",
        "needle NOT repo:Owner/Example",
        "needle AND other",
        "needle (repo:Owner/Example OR repo:other/place)",
        "needle | other",
        "needle/other/",
        "needle /repo:other\\/place/",
        '"open quote repo:Owner/Example',
        '"repo:other/place" needle',
        'needle"other"',
        'needle "x"repo:other/place',
        "needle path:src:repo:other/place",
        "needle \\ repo:other/place",
        "needle repo%3Aother/place",
        "needle\trepo:Owner/Example",
        "needle\nrepo:Owner/Example",
        "needle\u00a0repo:Owner/Example",
        "needle \uff52\uff45\uff50\uff4f\uff1aother/place",
        "a" * 250,
        "a" * 257,
    ],
)
@pytest.mark.anyio
async def test_search_bypasses_rejected(github, query):
    assert REPO.authorize("search_code", {"query": query}) is None
    await assert_rejected_on_wire(github, "search_code", {"query": query})


@pytest.mark.parametrize(
    "args",
    [
        {"owner": "other"},
        {"repo": "other"},
        {"repo": None},
        {"owner": "\u039fwner"},
        {"path": "../../other/repo"},
        {"path": "/../other"},
        {"path": "%2e%2e/other"},
        {"path": "//other"},
        {"path": "https://github.com/other/repo"},
        {"path": "file\rname"},
        {"ref": "refs/heads/../main"},
        {"sha": "other/repo"},
        {"url": "https://example.invalid"},
    ],
)
@pytest.mark.anyio
async def test_rejects_wrong_repository_or_unsafe_file_arguments(github, args):
    arguments = {"owner": "Owner", "repo": "Example", **args}
    assert REPO.authorize("get_file_contents", arguments) is None
    await assert_rejected_on_wire(github, "get_file_contents", arguments)


async def assert_rejected_on_wire(github, tool, arguments):
    registry = ToolRegistry()
    async with connect_github_tools(registry, REPO):
        result = await ToolExecutor(registry).execute(f"github__{tool}", json.dumps(arguments))
        assert result.error and result.error.code in {
            "GITHUB_REPOSITORY_SCOPE",
            "INVALID_ARGUMENTS",
        }
    assert github.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments",
    [
        {"page": 1.5},
        {"perPage": 2.5},
        {"sort": "updated"},
        {"query": "symbol path:../src"},
        {"query": "symbol path:src//nested"},
        {"query": "symbol path:/src"},
        {"query": "symbol path:src/*"},
        {"query": 'symbol path:"some directory"'},
    ],
)
async def test_search_rejects_unsupported_pagination_sort_and_path_syntax(github, arguments):
    await assert_rejected_on_wire(github, "search_code", {"query": "symbol", **arguments})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "location",
    [
        "/elsewhere",
        f"/{PAT}",
        f"https://other.invalid/mcp/?credential={PAT}",
        "http://api.githubcopilot.com/mcp/",
    ],
)
async def test_redirects_receive_no_credentials(github, caplog, location):
    github.overrides["initialize"] = AsyncMock(
        return_value=Response(307, headers={"Location": location})
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(MCPSetupError) as error:
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("redirect followed")
    assert len(github.requests) == 1
    assert github.clients[0].is_closed
    assert PAT not in str(error.value)
    assert PAT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tools", "explicit"),
    [
        ([FILE], False),
        ([FILE, SEARCH, FILE], False),
        ([FILE, SEARCH | {"description": PAT}], False),
        ([FILE, SEARCH | {"description": EXPLICIT_PAT}], True),
    ],
)
async def test_invalid_catalog_remains_atomic_and_closes_connection(
    github, tools, explicit, caplog
):
    github.tools = tools
    token = EXPLICIT_PAT if explicit else PAT
    github.token = token
    connection_options = (
        {"authentication": ExplicitGitHubAuth(CredentialPlaintext(token))} if explicit else {}
    )
    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG), pytest.raises(MCPSetupError) as error:
        async with connect_github_tools(registry, REPO, **connection_options):
            pytest.fail("unsafe catalog registered")
    assert registry.get_definitions() == []
    assert github.clients[0].is_closed
    assert token not in str(error.value)
    assert token not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"result": {"content": [{"type": "text", "text": PAT}]}}, "MCP_SENSITIVE_RESULT"),
        (
            {"result": {"content": [], "structuredContent": {"nested": [PAT]}}},
            "MCP_SENSITIVE_RESULT",
        ),
        (
            {"result": {"content": [{"type": "text", "text": PAT}], "isError": True}},
            "MCP_TOOL_ERROR",
        ),
        ({"error": {"code": -32603, "message": PAT}}, "MCP_PROTOCOL_ERROR"),
        ({"result": {"content": PAT}}, "MCP_PROTOCOL_ERROR"),
        ({"result": {"content": [{"type": "text", "text": "x" * 50_001}]}}, "MCP_RESULT_TOO_LARGE"),
    ],
)
async def test_remote_error_paths_sanitize_and_never_retry(github, caplog, payload, code):
    github.overrides["tools/call"] = AsyncMock(
        side_effect=lambda body: github.reply(body, **payload)
    )
    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG):
        async with connect_github_tools(registry, REPO):
            result = await ToolExecutor(registry).execute("github__get_file_contents", FILE_ARGS)
    assert result.error and result.error.code == code and not result.error.retryable
    assert len(github.calls) == 1
    assert PAT not in result.model_dump_json()
    assert PAT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "patch", "message"),
    [
        ("initialize", "connection.CONNECT_TIMEOUT_SECONDS", "connection setup timed out"),
        ("tools/list", "tools._DISCOVERY_TIMEOUT_SECONDS", "discovery timed out"),
    ],
)
async def test_remote_setup_deadlines(github, monkeypatch, method, patch, message):
    async def stall(_body):
        await asyncio.Future()

    github.overrides[method] = stall
    monkeypatch.setattr(f"preflight.mcp.{patch}", 0.05)
    with pytest.raises(MCPSetupError, match=message):
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("deadline was bypassed")
    assert github.clients[0].is_closed


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", [False, True])
async def test_remote_tool_timeout_and_cancellation(github, monkeypatch, cancel):
    started = asyncio.Event()

    async def stall(_body):
        started.set()
        await asyncio.Future()

    github.overrides["tools/call"] = stall
    if not cancel:
        monkeypatch.setattr("preflight.mcp.tools._REQUEST_TIMEOUT_SECONDS", 0.05)
    registry = ToolRegistry()

    async def run():
        async with connect_github_tools(registry, REPO):
            return await ToolExecutor(registry).execute("github__get_file_contents", FILE_ARGS)

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await asyncio.wait_for(task, 2)
            assert result.error and result.error.code == "MCP_TIMEOUT"
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert github.clients[0].is_closed
    assert len(github.calls) == 1
    assert (github.requests[-1][0].method == "DELETE") == (not cancel)


@pytest.mark.parametrize(
    ("tool", "args", "evidence"),
    [
        ("github__get_file_contents", FILE_ARGS, "available"),
        ("github__search_code", '{"query":"symbol"}', "available"),
        ("github__search_code", '{"query":"symbol OR repo:other/example"}', "unavailable"),
    ],
)
def test_cli_github_evidence_trace_and_connection_through_finalization(
    github,
    monkeypatch,
    capsys,
    analysis_payload,
    tool,
    args,
    evidence,
):
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setattr("sys.stdin", io.StringIO("Inspect a GitHub project"))
    monkeypatch.setattr("preflight.main.RepositoryTools", Mock(side_effect=AssertionError("local")))
    monkeypatch.setenv("GITHUB_MCP_URL", GITHUB_MCP_ENDPOINT)

    async def complete(*, messages, tools, finalization_reserve):
        assert "Owner/Example" in messages[0]["content"]
        assert PAT not in repr((messages, tools))
        assert {item["function"]["name"] for item in tools} == {
            "github__get_file_contents",
            "github__search_code",
        }
        return ChatCompletionMessage(
            role="assistant",
            tool_calls=[
                ChatCompletionMessageFunctionToolCall(
                    id="repo",
                    type="function",
                    function=Function(name=tool, arguments=args),
                )
            ],
        )

    async def generate(messages, _schema):
        assert not github.clients[0].is_closed
        assert f"Repository evidence status: {evidence}" in messages[-1]["content"]
        assert "provisional" in messages[-1]["content"]
        assert PAT not in repr(messages)
        return RequirementAnalysis.model_validate(analysis_payload)

    monkeypatch.setattr(
        "preflight.runtime.LLMClient",
        Mock(return_value=Mock(complete=complete, generate=generate, aclose=AsyncMock())),
    )
    assert main(["--github-repo", "Owner/Example", "--max-iterations", "1", "--trace-tools"]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["investigation_status"] == "max_iterations"
    assert result["repository_evidence_status"] == evidence
    trace = json.loads(captured.err)
    assert trace["source"] == "mcp:github" and trace["tool_name"] == tool
    assert PAT not in captured.out + captured.err
    assert github.clients[0].is_closed


@pytest.mark.parametrize("extra", [["--repo", "."], ["--mcp-stdio", "calc", "calc.py"]])
def test_cli_rejects_mixed_repository_modes(github, extra):
    with pytest.raises(SystemExit) as error:
        main(["--github-repo", "Owner/Example", *extra])
    assert error.value.code == 2
    assert github.clients == []


def test_cli_rejects_invalid_github_repository(github):
    with pytest.raises(SystemExit) as error:
        main(["--github-repo", "not-a-repository"])
    assert error.value.code == 2
    assert github.clients == []


def test_cli_does_not_create_model_client_if_github_auth_is_missing(github, monkeypatch, capsys):
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setattr("sys.stdin", io.StringIO("Inspect a GitHub project"))
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN")
    llm = Mock()
    monkeypatch.setattr("preflight.runtime.LLMClient", llm)
    assert main(["--github-repo", "Owner/Example"]) == 1
    llm.assert_not_called()
    assert github.clients == []
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in capsys.readouterr().err


@pytest.mark.anyio
@pytest.mark.parametrize("body_fails", [False, True])
async def test_remote_cleanup_deadline_preserves_body_outcome(
    github, monkeypatch, capsys, body_fails
):
    async def stall(_body):
        await asyncio.Future()

    github.overrides["DELETE"] = stall
    monkeypatch.setattr("preflight.mcp.connection.CLOSE_TIMEOUT_SECONDS", 0.05)
    outcome = pytest.raises(RuntimeError, match="analysis failure") if body_fails else nullcontext()
    with outcome:
        async with connect_github_tools(ToolRegistry(), REPO):
            if body_fails:
                raise RuntimeError("analysis failure")
    assert github.clients[0].is_closed
    assert github.requests[-1][0].method == "DELETE"
    assert capsys.readouterr().err == "Warning: Could not terminate the GitHub MCP session.\n"


def test_programmatic_github_target_cannot_inject_search_syntax():
    with pytest.raises(ValueError, match="owner/repo"):
        GitHubRepository("Owner", "Example OR org:other")


@pytest.mark.anyio
async def test_authentication_failure_sanitizes_server_diagnostic(github, caplog):
    github.overrides["initialize"] = AsyncMock(return_value=Response(401, text=PAT))
    with caplog.at_level(logging.DEBUG), pytest.raises(MCPSetupError, match="Could not connect"):
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("failed authentication accepted")
    assert PAT not in caplog.text
    assert len(github.requests) == 1
    assert github.clients[0].is_closed


class FailedResponseBody(AsyncByteStream):
    async def __aiter__(self):
        yield b'{"jsonrpc":"2.0",'
        raise ReadError(PAT)


def fail_request(kind):
    async def fail(body):
        if kind == "connect":
            raise ConnectError(PAT)
        return Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=FailedResponseBody(),
        )

    return fail


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["connect", "read"])
@pytest.mark.parametrize("method", ["initialize", "tools/list"])
async def test_sdk_transport_failure_during_setup(github, method, kind, caplog):
    github.overrides[method] = fail_request(kind)
    registry = ToolRegistry()
    # A dead transport should fail before the independent setup/discovery deadlines.
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(MCPSetupError, match="Could not connect") as caught,
    ):
        async with asyncio.timeout(2), connect_github_tools(registry, REPO):
            pytest.fail("disconnected SDK session returned")
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert PAT not in "".join(traceback.format_exception(caught.value))
    assert PAT not in caplog.text
    assert registry.get_definitions() == []
    assert github.clients[0].is_closed


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["connect", "read"])
async def test_sdk_transport_failure_disables_session(github, kind, caplog):
    github.overrides["tools/call"] = fail_request(kind)
    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG):
        async with asyncio.timeout(2), connect_github_tools(registry, REPO):
            executor = ToolExecutor(registry)
            for _ in range(2):
                result = await executor.execute("github__get_file_contents", FILE_ARGS)
                assert result.error and result.error.code == "MCP_CONNECTION_CLOSED"
                assert PAT not in result.model_dump_json()
            assert len(github.calls) == 1
    assert github.clients[0].is_closed
    assert PAT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content",
    [
        [],
        [{"type": "text", "text": " \n "}],
        RECORDED_FILE["content"][:1],
        [
            RECORDED_FILE["content"][0],
            {
                "type": "resource",
                "resource": {"uri": "repo://owner/example/image.png", "blob": "AA=="},
            },
        ],
        [{"type": "resource_link", "uri": "repo://owner/example/file", "name": "file"}],
    ],
)
async def test_unsupported_file_content_fails(github, content):
    github.result = {"content": content}
    registry = ToolRegistry()
    async with connect_github_tools(registry, REPO):
        result = await ToolExecutor(registry).execute("github__get_file_contents", FILE_ARGS)
    assert result.error and result.error.code == "MCP_UNSUPPORTED_CONTENT"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "code"),
    [(PAT, "MCP_SENSITIVE_RESULT"), ("é" * 25_001, "MCP_RESULT_TOO_LARGE")],
)
async def test_embedded_source_has_credential_and_utf8_byte_checks(github, text, code):
    status, block = RECORDED_FILE["content"]
    github.result = {"content": [status, block | {"resource": block["resource"] | {"text": text}}]}
    registry = ToolRegistry()
    async with connect_github_tools(registry, REPO):
        result = await ToolExecutor(registry).execute("github__get_file_contents", FILE_ARGS)
    assert result.error and result.error.code == code
    assert PAT not in result.model_dump_json()


@pytest.fixture
def recorded_spans(monkeypatch):
    spans = []
    tracer = Mock()

    @contextmanager
    def record(name, **options):
        span = Mock()
        spans.append((name, options, span))
        try:
            yield span
        except BaseException as error:
            if options["record_exception"]:
                span.record_exception(error)
            raise

    tracer.start_as_current_span.side_effect = record
    monkeypatch.setattr("mcp.shared._otel._tracer", tracer)
    return spans


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
@pytest.mark.parametrize("explicit", [False, True], ids=["operator", "explicit"])
async def test_server_error_cannot_reach_sdk_spans_or_public_errors(
    github, recorded_spans, caplog, method, explicit
):
    token = EXPLICIT_PAT if explicit else PAT
    github.token = token
    connection_options = (
        {"authentication": ExplicitGitHubAuth(CredentialPlaintext(token))} if explicit else {}
    )

    async def server_error(body):
        return github.reply(body, error={"code": -32603, "message": token, "data": {"key": token}})

    github.overrides[method] = server_error
    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG):
        if method == "tools/call":
            async with connect_github_tools(registry, REPO, **connection_options):
                result = await ToolExecutor(registry).execute(
                    "github__get_file_contents", FILE_ARGS
                )
                assert result.error and result.error.code == "MCP_PROTOCOL_ERROR"
                assert token not in result.model_dump_json()
        else:
            with pytest.raises(MCPSetupError) as caught:
                async with connect_github_tools(registry, REPO, **connection_options):
                    pytest.fail("server error accepted")
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert token not in "".join(traceback.format_exception(caught.value))
    statuses = [
        call
        for name, _, span in recorded_spans
        if name.startswith(f"MCP send {method}")
        for call in span.set_status.call_args_list
    ]
    assert len(statuses) == 1
    assert statuses[0].args[1] == "MCP server reported an error"
    assert all(token not in repr(span.mock_calls) for _, _, span in recorded_spans)
    assert token not in caplog.text


@pytest.mark.anyio
async def test_sdk_diagnostic_filter_leaves_unrelated_tasks_alone(github, caplog):
    ready = asyncio.Event()
    logger = logging.getLogger("httpx2")

    async def unrelated():
        await ready.wait()
        logger.warning("Unrelated HTTP diagnostic")

    task = asyncio.create_task(unrelated())
    try:
        async with connect_github_tools(ToolRegistry(), REPO):
            ready.set()
            await task
            logger.warning("Server-supplied error %s", PAT)
    finally:
        ready.set()
        await task
    assert "Unrelated HTTP diagnostic" in caplog.text
    assert "MCP SDK reported a connection or protocol diagnostic" in caplog.text
    assert PAT not in caplog.text


@pytest.mark.parametrize(
    "scenario",
    [
        "recorded_file",
        "no_search_hits",
        "unsupported_file",
        "connect",
        "read",
        "termination_http",
        "termination_read",
        "termination_timeout",
    ],
)
def test_cli_finalizes_with_available_content_and_preserves_stdout(
    github, monkeypatch, capsys, analysis_payload, scenario
):
    github.result = RECORDED_FILE
    evidence = "available"
    tool, arguments = "github__get_file_contents", FILE_ARGS
    if scenario == "no_search_hits":
        tool, arguments = "github__search_code", '{"query":"missing_symbol"}'
        github.result = {
            "content": [
                {"type": "text", "text": '{"incomplete_results":true,"items":[],"total_count":0}'}
            ]
        }
        evidence = "unavailable"
    elif scenario == "unsupported_file":
        github.result = {"content": RECORDED_FILE["content"][:1]}
        evidence = "unavailable"
    elif scenario in {"connect", "read"}:
        github.overrides["tools/call"] = fail_request(scenario)
        evidence = "unavailable"
    elif scenario == "termination_http":
        github.overrides["DELETE"] = AsyncMock(return_value=Response(503, text=PAT))
    elif scenario == "termination_read":
        github.overrides["DELETE"] = AsyncMock(side_effect=ReadError(PAT))
    elif scenario == "termination_timeout":

        async def stall(_body):
            await asyncio.Future()

        github.overrides["DELETE"] = stall
        monkeypatch.setattr("preflight.mcp.connection.CLOSE_TIMEOUT_SECONDS", 0.05)

    reply = ChatCompletionMessage(
        role="assistant",
        tool_calls=[
            ChatCompletionMessageFunctionToolCall(
                id="repo", type="function", function=Function(name=tool, arguments=arguments)
            )
        ],
    )

    async def generate(messages, _schema):
        assert f"Repository evidence status: {evidence}" in messages[-1]["content"]
        assert "provisional" in messages[-1]["content"]
        tool_message = next(message for message in messages if message["role"] == "tool")
        data = json.loads(tool_message["content"])
        if evidence == "available":
            status, embedded = RECORDED_FILE["content"]
            assert data["data"]["metadata"] == [status["text"]]
            assert data["data"]["resources"] == [
                {
                    "text": embedded["resource"]["text"],
                    "uri": embedded["resource"]["uri"],
                    "mime_type": "text/plain; charset=utf-8",
                }
            ]
            assert "Creates resume" in data["data"]["resources"][0]["text"].splitlines()
        elif scenario in {"connect", "read"}:
            assert data["error"]["code"] == "MCP_CONNECTION_CLOSED"
        else:
            assert data["error"]["code"] == "MCP_UNSUPPORTED_CONTENT"
        return RequirementAnalysis.model_validate(analysis_payload)

    llm = Mock(
        complete=AsyncMock(return_value=reply),
        generate=AsyncMock(side_effect=generate),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("preflight.runtime.LLMClient", Mock(return_value=llm))
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setattr("sys.stdin", io.StringIO("Inspect a GitHub project"))
    assert main(["--github-repo", "Owner/Example", "--max-iterations", "1"]) == 0
    llm.generate.assert_awaited_once()
    llm.aclose.assert_awaited_once()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "investigation_status": "max_iterations",
        "investigation_iterations": 1,
        "repository_evidence_status": evidence,
        "analysis": analysis_payload,
    }
    if scenario.startswith("termination_"):
        assert captured.err == "Warning: Could not terminate the GitHub MCP session.\n"
    assert PAT not in captured.out + captured.err
    assert github.clients[0].is_closed


@pytest.mark.anyio
async def test_caller_cancellation_during_delete_closes_client_and_propagates(github, capsys):
    started = asyncio.Event()

    async def stall(_body):
        started.set()
        await asyncio.Future()

    github.overrides["DELETE"] = stall

    async def run():
        async with connect_github_tools(ToolRegistry(), REPO):
            pass

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert github.clients[0].is_closed
    assert capsys.readouterr().err == ""


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["initialize", "tools/list"])
async def test_caller_cancellation_during_setup_propagates(github, method):
    started = asyncio.Event()

    async def stall(_body):
        started.set()
        await asyncio.Future()

    github.overrides[method] = stall

    async def run():
        async with connect_github_tools(ToolRegistry(), REPO):
            pytest.fail("cancelled setup reached investigation")

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert github.clients[0].is_closed


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
@pytest.mark.parametrize("client_close_fails", [False, True])
def test_cli_setup_transport_failure_leaves_stdout_empty(
    github, monkeypatch, capsys, caplog, recorded_spans, method, client_close_fails
):
    github.overrides[method] = fail_request("connect")
    if client_close_fails:

        async def close(_transport):
            raise_cleanup_error("httpcore2.connection")

        monkeypatch.setattr(MockTransport, "aclose", close)
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setattr("sys.stdin", io.StringIO("Inspect a GitHub project"))
    llm = Mock()
    monkeypatch.setattr("preflight.runtime.LLMClient", llm)
    assert main(["--github-repo", "Owner/Example"]) == 1
    llm.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    warnings = [SDK_WARNING, CLIENT_WARNING] if client_close_fails else [SDK_WARNING]
    assert captured.err.splitlines() == [
        *warnings,
        "Error: Could not connect to the MCP server or register its tools.",
    ]
    assert github.clients[0].is_closed
    assert_no_cleanup_credentials(captured, caplog, recorded_spans)


SDK_WARNING = "Warning: Could not shut down the MCP SDK transport."
DELETE_WARNING = "Warning: Could not terminate the GitHub MCP session."
CLIENT_WARNING = "Warning: Could not close the MCP HTTP client."


def raise_cleanup_error(logger):
    try:
        raise ValueError(f"{PAT}-context")
    except ValueError:
        logging.getLogger(logger).exception("%s-log", PAT)
        raise RuntimeError(f"{PAT}-message") from OSError(f"{PAT}-cause")


def inject_sdk_exit(monkeypatch, on_exit):
    original = mcp_http.streamable_http_client

    @asynccontextmanager
    async def transport(*args, **kwargs):
        try:
            async with original(*args, **kwargs) as streams:
                yield streams
        finally:
            await on_exit()

    monkeypatch.setattr(mcp_http, "streamable_http_client", transport)


def assert_no_cleanup_credentials(captured, caplog, recorded_spans):
    assert PAT not in captured.out + captured.err + caplog.text
    assert all(PAT not in repr(span.mock_calls) for _, _, span in recorded_spans)


@pytest.mark.parametrize(
    ("failure", "warnings"),
    [
        ("sdk_timeout", [SDK_WARNING]),
        ("client_close", [CLIENT_WARNING]),
        ("all_stages", [SDK_WARNING, DELETE_WARNING, CLIENT_WARNING]),
        ("sigint", [CLIENT_WARNING, "", "Error: Interrupted."]),
    ],
)
def test_cli_http_cleanup_preserves_completed_analysis_or_interrupt(
    github, monkeypatch, capsys, caplog, recorded_spans, analysis_payload, failure, warnings
):
    tasks = {}
    cleanup_steps = []
    if failure == "sdk_timeout":
        # CLI uses asyncio.run. Its shutdown would hang here if the worker were
        # abandoned without a cancellation request.
        monkeypatch.setattr(connection, "CLOSE_TIMEOUT_SECONDS", 0.2)

    async def sdk_exit():
        tasks["sdk"] = asyncio.current_task()
        try:
            if failure == "sdk_timeout":
                await asyncio.Future()
            if failure == "all_stages":
                try:
                    raise_cleanup_error("mcp.client.streamable_http")
                except RuntimeError as error:
                    raise BaseExceptionGroup(
                        f"{PAT}-group", [error, asyncio.CancelledError(f"{PAT}-worker")]
                    ) from error
        finally:
            cleanup_steps.append("sdk")

    async def delete(_body):
        cleanup_steps.append("delete")
        if failure == "all_stages":
            raise_cleanup_error("httpx2")
        return Response(204)

    async def close(_transport):
        cleanup_steps.append("client")
        if failure == "sigint":
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(0)
        if failure != "sdk_timeout":
            raise_cleanup_error("httpcore2.connection")

    inject_sdk_exit(monkeypatch, sdk_exit)
    github.overrides["DELETE"] = delete
    monkeypatch.setattr(MockTransport, "aclose", close)
    first = ChatCompletionMessage(
        role="assistant",
        tool_calls=[
            ChatCompletionMessageFunctionToolCall(
                id="repo",
                type="function",
                function=Function(name="github__get_file_contents", arguments=FILE_ARGS),
            )
        ],
    )
    llm = Mock(
        complete=AsyncMock(
            side_effect=[first, ChatCompletionMessage(role="assistant", content="Repository read.")]
        ),
        generate=AsyncMock(return_value=RequirementAnalysis.model_validate(analysis_payload)),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("preflight.runtime.LLMClient", Mock(return_value=llm))
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setattr("sys.stdin", io.StringIO("Inspect a GitHub project"))
    with caplog.at_level(logging.DEBUG):
        status = main(["--github-repo", "Owner/Example"])

    captured = capsys.readouterr()
    assert captured.err.splitlines() == warnings
    assert cleanup_steps == ["sdk", "delete", "client"]
    assert tasks["sdk"].done()
    llm.generate.assert_awaited_once()
    if failure == "sigint":
        assert status == 130
        assert captured.out == ""
    else:
        assert status == 0
        assert json.loads(captured.out) == {
            "investigation_status": "completed",
            "investigation_iterations": 2,
            "repository_evidence_status": "available",
            "analysis": analysis_payload,
        }
    assert_no_cleanup_credentials(captured, caplog, recorded_spans)


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["initialize", "setup_deadline", "investigation"])
async def test_primary_failure_survives_sdk_and_client_cleanup_failure(
    github, monkeypatch, capsys, caplog, recorded_spans, phase
):
    async def close(_transport):
        raise_cleanup_error("httpcore2.connection")

    async def sdk_exit():
        raise_cleanup_error("mcp.client.streamable_http")

    async def stall(_body):
        await asyncio.Future()

    if phase == "initialize":
        github.overrides["initialize"] = AsyncMock(return_value=Response(401, text=PAT))
    elif phase == "setup_deadline":
        github.overrides["initialize"] = stall
        monkeypatch.setattr(connection, "CONNECT_TIMEOUT_SECONDS", 0.05)
    inject_sdk_exit(monkeypatch, sdk_exit)
    monkeypatch.setattr(MockTransport, "aclose", close)
    primary = RuntimeError("Primary investigation failed")
    expected = RuntimeError if phase == "investigation" else MCPSetupError
    registry = ToolRegistry()
    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as caught:
        async with connect_github_tools(registry, REPO):
            assert phase == "investigation"
            raise primary

    if phase == "investigation":
        assert caught.value is primary
    elif phase == "setup_deadline":
        assert str(caught.value) == "MCP connection setup timed out."
    else:
        assert str(caught.value) == "Could not connect to the MCP server or register its tools."
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert PAT not in "".join(traceback.format_exception(caught.value))
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [SDK_WARNING, CLIENT_WARNING]
    assert github.clients[0].is_closed  # HTTPX sets this before closing its underlying resources.
    assert_no_cleanup_credentials(captured, caplog, recorded_spans)


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_at", ["analysis", "delete", "client_close"])
async def test_caller_cancellation_remains_cancelled_when_client_close_fails(
    github, monkeypatch, capsys, caplog, recorded_spans, cancel_at
):
    started = asyncio.Event()
    release_close = asyncio.Event()

    async def delete(_body):
        if cancel_at != "delete":
            return Response(204)
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise_cleanup_error("httpx2")

    async def close(_transport):
        if cancel_at == "client_close":
            started.set()
            await release_close.wait()
        raise_cleanup_error("httpcore2.connection")

    github.overrides["DELETE"] = delete
    monkeypatch.setattr(MockTransport, "aclose", close)

    async def investigate():
        async with connect_github_tools(ToolRegistry(), REPO):
            if cancel_at == "analysis":
                started.set()
                await asyncio.Future()

    with caplog.at_level(logging.DEBUG):
        task = asyncio.create_task(investigate())
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            task.cancel("caller interrupted")
            release_close.set()
            with pytest.raises(asyncio.CancelledError, match="caller interrupted") as caught:
                await task

    assert task.cancelled()
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert PAT not in "".join(traceback.format_exception(caught.value))
    captured = capsys.readouterr()
    expected = [DELETE_WARNING, CLIENT_WARNING] if cancel_at == "delete" else [CLIENT_WARNING]
    assert captured.err.splitlines() == expected
    assert_no_cleanup_credentials(captured, caplog, recorded_spans)


@pytest.mark.anyio
async def test_cleanup_deadline_cancels_and_drains_stalled_workers(github, monkeypatch, capsys):
    tasks_before = asyncio.all_tasks()
    steps = []

    def stall(stage):
        async def stall_stage(*_args):
            try:
                await asyncio.Future()
            finally:
                steps.append(stage)

        return stall_stage

    monkeypatch.setattr(connection, "CLOSE_TIMEOUT_SECONDS", 0.2)
    inject_sdk_exit(monkeypatch, stall("sdk"))
    github.overrides["DELETE"] = stall("delete")
    monkeypatch.setattr(MockTransport, "aclose", stall("client"))

    async with asyncio.timeout(1), connect_github_tools(ToolRegistry(), REPO):
        pass

    assert steps == ["sdk", "delete", "client"]
    assert not asyncio.all_tasks() - tasks_before
    assert capsys.readouterr().err.splitlines() == [SDK_WARNING, DELETE_WARNING, CLIENT_WARNING]


@pytest.mark.anyio
async def test_uncooperative_sdk_exit_does_not_block_local_cleanup(github, monkeypatch, capsys):
    release = asyncio.Event()
    sdk_tasks = []

    async def stall():
        task = asyncio.current_task()
        assert task is not None
        sdk_tasks.append(task)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release.wait()

    monkeypatch.setattr(connection, "CLOSE_TIMEOUT_SECONDS", 0.2)
    inject_sdk_exit(monkeypatch, stall)

    try:
        async with asyncio.timeout(1), connect_github_tools(ToolRegistry(), REPO):
            pass
        assert len(sdk_tasks) == 1 and not sdk_tasks[0].done()
        assert github.requests[-1][0].method == "DELETE"
        assert github.clients[0].is_closed
        assert capsys.readouterr().err.splitlines() == [SDK_WARNING]
    finally:
        release.set()
        await asyncio.gather(*sdk_tasks)


@pytest.mark.anyio
async def test_refused_remote_termination_warns_and_closes_client(github, capsys):
    github.overrides["DELETE"] = AsyncMock(return_value=Response(405))

    async with connect_github_tools(ToolRegistry(), REPO):
        pass

    assert github.clients[0].is_closed
    assert capsys.readouterr().err.splitlines() == [DELETE_WARNING]


@pytest.mark.anyio
@pytest.mark.parametrize("primary_failure", [False, True])
async def test_repeated_cancellation_during_sdk_exit_skips_delete_and_drains_workers(
    github, monkeypatch, primary_failure
):
    teardown = asyncio.Event()
    release = asyncio.Event()
    before = asyncio.all_tasks()

    async def sdk_exit():
        teardown.set()
        await release.wait()

    inject_sdk_exit(monkeypatch, sdk_exit)

    async def investigate():
        async with connect_github_tools(ToolRegistry(), REPO):
            if primary_failure:
                raise RuntimeError("Primary analysis failure")

    task = asyncio.create_task(investigate())
    async with asyncio.timeout(5):
        await teardown.wait()
        task.cancel("first cancellation")
        await asyncio.sleep(0)
        task.cancel("second cancellation")
        await asyncio.sleep(0)
        assert not github.clients[0].is_closed
        release.set()
        if primary_failure:
            with pytest.raises(RuntimeError, match="Primary analysis failure"):
                await task
        else:
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                await task

    assert github.clients[0].is_closed
    assert "authorization" not in github.clients[0].headers
    assert all(request.method != "DELETE" for request, _ in github.requests)
    assert not (asyncio.all_tasks() - before)


_ONBOARDING_PAT = "github_pat_fixture_only_synthetic_credential"


@pytest.fixture
def github_validation(github, monkeypatch):
    github.token = _ONBOARDING_PAT
    replies = {"/user": {"id": 42}, "/repos/Owner/Example": {"full_name": "owner/example"}}
    requests = []

    async def rest(request):
        requests.append(request)
        assert request.url.host == "api.github.com"
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {_ONBOARDING_PAT}"
        data = replies[request.url.path]
        if isinstance(data, int):
            return Response(
                data, headers={"Location": "https://other.invalid/"}, text=_ONBOARDING_PAT
            )
        return Response(200, stream=ByteStream(json.dumps(data).encode()))

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return AsyncClient(transport=MockTransport(rest), **kwargs)

    async def read_tools(body):
        search = {"items": [], "total_count": 0, "incomplete_results": False}
        result = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(search)
                    if body["params"]["name"] == "search_code"
                    else "README",
                }
            ],
        }
        return github.reply(body, result=result)

    github.overrides["tools/call"] = read_tools
    monkeypatch.setattr("preflight.repository_config.github_validation.httpx2.AsyncClient", client)
    return replies, requests


@pytest.mark.anyio
async def test_onboarding_validation_probes_both_scoped_tools(github_validation, github, caplog):
    _, requests = github_validation
    with caplog.at_level(logging.DEBUG):
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    assert [request.url.path for request in requests] == ["/user", "/repos/Owner/Example"]
    assert github.calls == [
        {
            "name": "get_file_contents",
            "arguments": {"owner": "Owner", "repo": "Example", "path": "/"},
        },
        {"name": "search_code", "arguments": {"query": "repo:Owner/Example readme", "perPage": 1}},
    ]
    assert github.clients[0].is_closed
    assert _ONBOARDING_PAT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "reply", "expect"),
    [
        ("/user", 401, "expired"),
        ("/user", {"id": False}, "identity"),
        ("/repos/Owner/Example", 404, "denied access"),
        ("/repos/Owner/Example", 403, "organization approval"),
        ("/repos/Owner/Example", 301, "access information"),
        ("/repos/Owner/Example", {"full_name": "other/example"}, "identity"),
    ],
)
async def test_onboarding_validation_rejects_unverified_access(
    github_validation, github, path, reply, expect
):
    replies, _ = github_validation
    replies[path] = reply
    with pytest.raises(GitHubConnectionError, match=expect) as caught:
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    assert _ONBOARDING_PAT not in str(caught.value)
    assert not github.calls


@pytest.mark.anyio
async def test_onboarding_requires_fine_grained_pat_and_working_mcp(
    github_validation, github, caplog
):
    _, requests = github_validation
    with pytest.raises(GitHubConnectionError, match="fine-grained"):
        await validate_github_connection(REPO, CredentialPlaintext("ghp_synthetic"))
    assert not requests
    github.tools = [FILE]
    with pytest.raises(GitHubConnectionError, match="could not read and search"):
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    github.tools = [FILE, SEARCH]
    github.overrides.pop("tools/call")
    github.result = {"isError": True, "content": [{"type": "text", "text": _ONBOARDING_PAT}]}
    with pytest.raises(GitHubConnectionError, match="could not read and search") as caught:
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    assert _ONBOARDING_PAT not in str(caught.value) + caplog.text
    assert len(github.calls) == 1  # A failed file read ends the probe.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("items", "incomplete", "is_error", "outcome"),
    [
        ([], False, False, "no_hits"),
        ([], True, False, "incomplete"),
        ([{"path": "content-that-must-not-be-logged"}], False, False, "hits"),
        ([], False, True, "MCP_TOOL_ERROR"),
        ([], None, False, "MCP_UNSUPPORTED_CONTENT"),
    ],
)
@pytest.mark.parametrize("structured", [False, True])
async def test_onboarding_distinguishes_search_outcomes(
    github_validation, github, caplog, items, incomplete, is_error, outcome, structured
):
    read_tools = github.overrides["tools/call"]

    async def tools(body):
        if body["params"]["name"] != "search_code":
            return await read_tools(body)
        page = {"items": items, "total_count": len(items), "incomplete_results": incomplete}
        payload = (
            {"structuredContent": page, "content": []}
            if structured
            else {"content": [{"type": "text", "text": json.dumps(page)}]}
        )
        return github.reply(body, result={**payload, "isError": is_error})

    github.overrides["tools/call"] = tools
    expected = (
        pytest.raises(GitHubConnectionError, match="could not read and search")
        if outcome.startswith("MCP_")
        else nullcontext()
    )
    with caplog.at_level(logging.INFO, logger="preflight.diagnostics"), expected:
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    stages = [
        (entry["stage"], entry["outcome"])
        for record in caplog.records
        if record.name == "preflight.diagnostics"
        and (entry := json.loads(record.message))["event"] == "forge.repository_validation.stage"
    ]
    assert stages == [
        ("rest_identity", "ok"),
        ("rest_repository", "ok"),
        ("mcp_initialize", "ok"),
        ("mcp_discovery", "ok"),
        ("get_file_contents", "ok"),
        ("search_code", outcome),
    ]
    assert "content-that-must-not-be-logged" not in caplog.text
    assert _ONBOARDING_PAT not in caplog.text


@pytest.mark.anyio
async def test_onboarding_cleanup_cannot_overturn_success(
    github_validation, github, monkeypatch, capsys
):
    monkeypatch.setattr("preflight.repository_config.github_validation._MCP_SECONDS", 0.25)

    async def slow_delete(_):
        await asyncio.sleep(0.35)
        return Response(405)

    github.overrides["DELETE"] = slow_delete
    await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    assert github.clients[0].is_closed
    assert capsys.readouterr().err.splitlines() == [DELETE_WARNING]


@pytest.mark.anyio
async def test_onboarding_identifies_search_deadline(
    github_validation, github, monkeypatch, caplog
):
    monkeypatch.setattr("preflight.repository_config.github_validation._MCP_SECONDS", 0.25)
    read_tools = github.overrides["tools/call"]

    async def tools(body):
        if body["params"]["name"] == "search_code":
            await asyncio.Event().wait()
        return await read_tools(body)

    github.overrides["tools/call"] = tools
    with (
        caplog.at_level(logging.INFO, logger="preflight.diagnostics"),
        pytest.raises(GitHubConnectionError, match="could not read and search"),
    ):
        await validate_github_connection(REPO, CredentialPlaintext(_ONBOARDING_PAT))
    assert '"stage":"search_code","outcome":"timeout"' in caplog.text
    assert all(request.method != "DELETE" for request, _ in github.requests)
    assert github.clients[0].is_closed
