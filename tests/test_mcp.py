import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import (
    REQUEST_TIMEOUT,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ImageContent,
    ListToolsRequest,
    ListToolsResult,
    TextContent,
)
from mcp.types import Tool as MCPTool

from preflight.mcp import MCPSetupError
from preflight.mcp.stdio import MCPSetupError as StdioSetupError
from preflight.mcp.stdio import connect_stdio_tools
from preflight.mcp.stdio import register_mcp_tools as register_stdio_tools
from preflight.mcp.tools import register_mcp_tools
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools

pytestmark = pytest.mark.anyio
SERVER = Path(__file__).parent / "fixtures" / "calculator_mcp_server.py"
SCHEMA = {
    "type": "object",
    "properties": {"a": {"$ref": "#/$defs/integer"}},
    "required": ["a"],
    "additionalProperties": False,
    "$defs": {"integer": {"type": "integer"}},
}


def advertised(name):
    return MCPTool(name=name, description=f"Execute {name}", input_schema=SCHEMA)


def client_with_tools(*tools):
    client = Mock()
    client.list_tools = AsyncMock(return_value=ListToolsResult(tools=list(tools)))
    client.call_tool = AsyncMock(return_value=CallToolResult(content=[]))

    async def send_request(request, result_type):
        if isinstance(request, ListToolsRequest):
            assert result_type is ListToolsResult
            assert request.params is not None
            return await client.list_tools(cursor=request.params.cursor)
        assert isinstance(request, CallToolRequest)
        assert result_type is CallToolResult
        return await client.call_tool(request.params.name, request.params.arguments)

    client.send_request = AsyncMock(side_effect=send_request)
    return client


async def test_discovery_paginates_and_binds_names_and_clients(tmp_path):
    (tmp_path / "evidence.py").touch()
    registry = ToolRegistry()
    register_repository_tools(registry, RepositoryTools(tmp_path))
    first = client_with_tools()
    first.list_tools.side_effect = [
        ListToolsResult(tools=[advertised("add")], next_cursor="page-2"),
        ListToolsResult(tools=[advertised("multiply")]),
    ]
    other = client_with_tools(advertised("add"))
    first.call_tool.side_effect = [
        CallToolResult(content=[], structured_content={"result": 3}),
        CallToolResult(content=[], structured_content={"result": 6}),
    ]
    other.call_tool.return_value = CallToolResult(content=[TextContent(text="other")])

    await register_mcp_tools(registry, "calc", first)
    await register_mcp_tools(registry, "second", other)

    assert first.list_tools.await_args_list == [call(cursor=None), call(cursor="page-2")]
    assert [definition["function"]["name"] for definition in registry.get_definitions()] == [
        "list_files",
        "search_code",
        "read_file",
        "calc__add",
        "calc__multiply",
        "second__add",
    ]
    assert registry.get_definitions()[3]["function"] == {
        "name": "calc__add",
        "description": "Execute add",
        "parameters": SCHEMA,
    }
    local = registry.get("list_files")
    remote = registry.get("calc__add")
    assert local is not None and local.source == "local"
    assert remote is not None and remote.source == "mcp:calc"

    executor = ToolExecutor(registry)
    assert (await executor.execute("list_files", '{"directory":"."}')).data == ["evidence.py"]
    invalid = await executor.execute("calc__add", '{"a": "1"}')
    assert invalid.error is not None and invalid.error.code == "INVALID_ARGUMENTS"
    first.call_tool.assert_not_called()

    assert (await executor.execute("calc__add", '{"a":1}')).data == {"result": 3}
    assert (await executor.execute("calc__multiply", '{"a":2}')).data == {"result": 6}
    assert (await executor.execute("second__add", '{"a":3}')).data == "other"
    assert first.call_tool.await_args_list == [
        call("add", {"a": 1}),
        call("multiply", {"a": 2}),
    ]
    other.call_tool.assert_awaited_once_with("add", {"a": 3})


async def test_duplicate_discovery_fails_atomically():
    registry = ToolRegistry()
    initial = client_with_tools(advertised("add"))
    await register_mcp_tools(registry, "calc", initial)

    with pytest.raises(ValueError, match="already registered"):
        await register_mcp_tools(
            registry, "calc", client_with_tools(advertised("multiply"), advertised("add"))
        )
    with pytest.raises(ValueError, match="already registered"):
        await register_mcp_tools(
            registry, "other", client_with_tools(advertised("add"), advertised("add"))
        )
    assert [item["function"]["name"] for item in registry.get_definitions()] == ["calc__add"]


async def test_discovery_rejects_a_repeated_cursor():
    registry = ToolRegistry()
    client = client_with_tools()
    client.list_tools.return_value = ListToolsResult(tools=[advertised("add")], next_cursor="again")
    with pytest.raises(MCPSetupError, match="pagination"):
        await register_mcp_tools(registry, "calc", client)

    assert client.list_tools.await_count == 2
    assert registry.get_definitions() == []


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (CallToolResult(content=[], structured_content=0), 0),
        (CallToolResult(content=[TextContent(text="fallback")], structured_content=None), None),
        (
            CallToolResult(content=[TextContent(text="first"), TextContent(text="second")]),
            "first\nsecond",
        ),
        (CallToolResult(content=[]), None),
    ],
)
async def test_normalizes_success(reply, expected):
    registry = ToolRegistry()
    client = client_with_tools(advertised("add"))
    client.call_tool.return_value = reply
    await register_mcp_tools(registry, "calc", client)

    result = await ToolExecutor(registry).execute("calc__add", '{"a":1}')
    assert result.success and result.error is None
    assert result.data == expected


@pytest.mark.parametrize(
    ("reply", "exception", "code"),
    [
        (
            CallToolResult(content=[TextContent(text="private error")], is_error=True),
            None,
            "MCP_TOOL_ERROR",
        ),
        (None, MCPError(-32603, "private detail"), "MCP_PROTOCOL_ERROR"),
        (None, MCPError(REQUEST_TIMEOUT, "private timeout"), "MCP_TIMEOUT"),
        (None, TimeoutError("private timeout"), "MCP_TIMEOUT"),
        (None, RuntimeError("private invalid response"), "MCP_PROTOCOL_ERROR"),
        (
            CallToolResult(content=[TextContent(text="é" * 26_000)]),
            None,
            "MCP_RESULT_TOO_LARGE",
        ),
        (
            CallToolResult(content=[ImageContent(data="dGVzdA==", mime_type="image/png")]),
            None,
            "MCP_UNSUPPORTED_CONTENT",
        ),
    ],
)
async def test_normalizes_failures_without_leaking_payload_or_retrying(reply, exception, code):
    registry = ToolRegistry()
    client = client_with_tools(advertised("add"))
    client.call_tool.side_effect = exception
    client.call_tool.return_value = reply
    await register_mcp_tools(registry, "calc", client)

    result = await ToolExecutor(registry).execute("calc__add", '{"a":1}')
    assert not result.success and result.data is None
    assert result.error is not None and result.error.code == code
    assert not result.error.retryable
    assert "private" not in result.model_dump_json()
    client.call_tool.assert_awaited_once_with("add", {"a": 1})


@pytest.fixture
def mocked_connection(monkeypatch):
    client = client_with_tools(advertised("add"))
    context = Mock()
    context.__aenter__ = AsyncMock(return_value=Mock(session=client))
    context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr("preflight.mcp.stdio.Client", Mock(return_value=context))
    return client, context


async def test_connection_lifecycle_on_success_and_body_failure(mocked_connection):
    _, context = mocked_connection
    async with connect_stdio_tools(ToolRegistry(), "calc", SERVER):
        context.__aenter__.assert_awaited_once()
        context.__aexit__.assert_not_called()
    context.__aexit__.assert_awaited_once_with(context, None, None, None)

    context.reset_mock()
    with pytest.raises(RuntimeError, match="analysis failure"):
        async with connect_stdio_tools(ToolRegistry(), "calc", SERVER):
            raise RuntimeError("analysis failure")
    context.__aexit__.assert_awaited_once_with(context, None, None, None)


async def test_discovery_failure_closes_open_connection(mocked_connection):
    client, context = mocked_connection
    client.list_tools.side_effect = MCPError(-32603, "private discovery failure")
    with pytest.raises(MCPSetupError, match="Could not connect") as error:
        async with connect_stdio_tools(ToolRegistry(), "calc", SERVER):
            pytest.fail("setup failed before entering the analysis")

    assert "private" not in str(error.value)
    context.__aexit__.assert_awaited_once_with(context, None, None, None)


async def test_cancellation_propagates_and_closes_connection(mocked_connection):
    client, context = mocked_connection
    started = asyncio.Event()

    async def wait_for_cancel(*_):
        started.set()
        await asyncio.Future()

    client.call_tool.side_effect = wait_for_cancel

    async def analyze():
        registry = ToolRegistry()
        async with connect_stdio_tools(registry, "calc", SERVER):
            await ToolExecutor(registry).execute("calc__add", '{"a":1}')

    task = asyncio.create_task(analyze())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    client.call_tool.assert_awaited_once_with("add", {"a": 1})
    context.__aexit__.assert_awaited_once_with(context, None, None, None)


async def test_live_stdio_process_exits_on_cancellation(tmp_path):
    started = asyncio.Event()
    pid_file = tmp_path / "server.pid"
    script = tmp_path / "calculator.py"
    script.write_text(
        "import os, runpy\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"runpy.run_path({str(SERVER)!r}, run_name='__main__')\n"
    )

    async def investigate():
        registry = ToolRegistry()
        async with connect_stdio_tools(registry, "calc", script):
            result = await ToolExecutor(registry).execute("calc__add", '{"a":1,"b":2}')
            assert result.data == {"result": 3}
            started.set()
            await asyncio.Future()

    task = asyncio.create_task(investigate())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_call_deadline_includes_blocked_send_and_dispatches_once(monkeypatch):
    monkeypatch.setattr("preflight.mcp.tools._REQUEST_TIMEOUT_SECONDS", 0.02)
    registry = ToolRegistry()
    client = client_with_tools(advertised("add"))
    await register_mcp_tools(registry, "calc", client)

    async def blocked_write(*_):
        await asyncio.Future()

    client.send_request.reset_mock(side_effect=True)
    client.send_request.side_effect = blocked_write
    result = await asyncio.wait_for(
        ToolExecutor(registry).execute("calc__add", '{"a":1}'), timeout=1
    )

    assert result.error is not None and result.error.code == "MCP_TIMEOUT"
    assert not result.error.retryable
    client.send_request.assert_awaited_once_with(
        CallToolRequest(params=CallToolRequestParams(name="add", arguments={"a": 1})),
        CallToolResult,
    )


async def test_discovery_deadline_covers_all_pages_and_closes_connection(
    monkeypatch, mocked_connection
):
    client, context = mocked_connection
    registry = ToolRegistry()
    monkeypatch.setattr("preflight.mcp.tools._DISCOVERY_TIMEOUT_SECONDS", 0.1)

    async def slow_page(cursor):
        await asyncio.sleep(0.06)
        return ListToolsResult(tools=[advertised("add")], next_cursor=cursor or "next")

    client.list_tools.side_effect = slow_page
    with pytest.raises(MCPSetupError, match="discovery timed out"):
        async with connect_stdio_tools(registry, "calc", SERVER):
            pytest.fail("discovery should have timed out")

    assert client.list_tools.await_args_list == [call(cursor=None), call(cursor="next")]
    assert registry.get_definitions() == []
    context.__aexit__.assert_awaited_once_with(context, None, None, None)


async def test_real_setup_timeout_reaps_server(monkeypatch, tmp_path):
    monkeypatch.setattr("preflight.mcp.connection.CONNECT_TIMEOUT_SECONDS", 0.5)
    pid_file = tmp_path / "pid"
    script = tmp_path / "server.py"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "sys.stdin.read()\n"
    )

    with pytest.raises(MCPSetupError, match="connection setup timed out"):
        async with connect_stdio_tools(ToolRegistry(), "calc", script):
            pytest.fail("setup should have timed out")

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_aliases_preserve_compatible_names_and_dispatch_original_names():
    names = ["write.notes", "write_notes", "a" * 128, "a" * 127 + "b"]
    client = client_with_tools(*(advertised(name) for name in names))
    first = ToolRegistry()
    await register_mcp_tools(first, "calc", client)
    aliases = [item["function"]["name"] for item in first.get_definitions()]
    assert len(set(aliases)) == len(names)
    assert aliases[1] == "calc__write_notes"
    assert all(len(alias) <= 64 and "." not in alias for alias in aliases)

    reversed_registry = ToolRegistry()
    reversed_client = client_with_tools(*(advertised(name) for name in reversed(names)))
    await register_mcp_tools(reversed_registry, "calc", reversed_client)
    assert [item["function"]["name"] for item in reversed_registry.get_definitions()] == (
        list(reversed(aliases))
    )

    # A compatible name can deliberately occupy a generated alias.
    colliding_name = aliases[0].removeprefix("calc__")
    colliding = ToolRegistry()
    await register_mcp_tools(
        colliding, "calc", client_with_tools(advertised(names[0]), advertised(colliding_name))
    )
    fallback, reserved = [item["function"]["name"] for item in colliding.get_definitions()]
    assert reserved == aliases[0] and fallback != reserved

    for alias in aliases:
        assert (await ToolExecutor(first).execute(alias, '{"a":2}')).success
    assert client.call_tool.await_args_list == [call(name, {"a": 2}) for name in names]


@pytest.mark.parametrize(
    "schema",
    [
        {"pattern": "(a+)+$"},
        {"patternProperties": {"(a+)+$": {"type": "string"}}},
        {"anyOf": [{"type": "object"}]},
        {"uniqueItems": True},
        {"$ref": "https://example.invalid/schema"},
        {"$ref": "#/description", "description": "not a schema"},
        {"$ref": "#/$defs/again", "$defs": {"again": {"$ref": "#/$defs/again"}}},
        {"x-mcp-header": "unsafe"},
        {"default": {"nested": [[["deep"]]]}},
    ],
)
@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
async def test_discovery_rejects_unsupported_schemas_atomically(schema, field):
    if "default" in schema:
        value = "deep"
        for _ in range(25):
            value = [value]
        schema = {"default": value}
    tool = advertised("bad").model_copy(update={field: schema})
    registry = ToolRegistry()
    with pytest.raises(ValueError):
        await register_mcp_tools(registry, "calc", client_with_tools(advertised("valid"), tool))
    assert registry.get_definitions() == []


@pytest.mark.parametrize(
    ("count", "description", "error", "message"),
    [
        (65, "", MCPSetupError, "count limit"),
        (1, "é" * 17_000, ValueError, "size limit"),
        (6, "é" * 12_000, ValueError, "size limit"),
    ],
)
async def test_discovery_bounds_tool_count_and_metadata(count, description, error, message):
    registry = ToolRegistry()
    tools = [
        advertised(f"tool-{i}").model_copy(update={"description": description})
        for i in range(count)
    ]
    with pytest.raises(error, match=message):
        await register_mcp_tools(registry, "calc", client_with_tools(*tools))
    assert not registry.get_definitions()


async def test_bounded_output_schema_validation_and_argument_size():
    registry = ToolRegistry()
    tool = advertised("add").model_copy(update={"output_schema": {"type": "integer"}})
    client = client_with_tools(tool)
    await register_mcp_tools(registry, "calc", client)
    executor = ToolExecutor(registry)
    too_large = await executor.execute("calc__add", " " * 50_001)
    assert too_large.error is not None and too_large.error.code == "ARGUMENTS_TOO_LARGE"
    client.call_tool.assert_not_called()

    client.call_tool.return_value = CallToolResult(content=[], structured_content="private output")
    invalid = await executor.execute("calc__add", '{"a":1}')
    assert invalid.error is not None and invalid.error.code == "MCP_PROTOCOL_ERROR"
    assert "private" not in invalid.model_dump_json()

    client.call_tool.return_value = CallToolResult(content=[], structured_content=2)
    assert (await executor.execute("calc__add", '{"a":1}')).data == 2


def test_malformed_sdk_notifications_keep_marker_out_of_subprocess_streams(tmp_path):
    marker = "harmless-payload-marker"
    script = tmp_path / "mcp_server.py"
    script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    method = request['method']\n"
        "    if method == 'initialize':\n"
        "        result = dict(protocolVersion=request['params']['protocolVersion'], "
        "capabilities={'tools': {}}, serverInfo={'name': 'fixture', 'version': '1'})\n"
        "    elif method == 'tools/list':\n"
        f"        print({marker!r}, flush=True)\n"
        "        print(json.dumps(dict(jsonrpc='2.0', method='notifications/progress', "
        f"params={{'progressToken': {{'value': {marker!r}}}, 'progress': 1}})), flush=True)\n"
        "        result = {'tools': []}\n"
        "    elif 'id' in request:\n"
        "        print(json.dumps(dict(jsonrpc='2.0', id=request['id'], "
        "error={'code': -32601, 'message': 'Method not found'})), flush=True)\n"
        "        continue\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps(dict(jsonrpc='2.0', id=request['id'], result=result)), flush=True)\n"
    )
    client = (
        "import asyncio, logging, sys\n"
        "from pathlib import Path\n"
        "from preflight.mcp.stdio import connect_stdio_tools\n"
        "from preflight.tools.registry import ToolRegistry\n"
        "logging.basicConfig(level=logging.DEBUG)\n"
        "async def run():\n"
        "    async with connect_stdio_tools(ToolRegistry(), 'test', Path(sys.argv[1])):\n"
        "        await asyncio.sleep(0.05)\n"
        "asyncio.run(run())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", client, str(script)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert marker not in result.stdout
    assert marker not in result.stderr
    assert "MCP SDK rejected a malformed notification" in result.stderr
    assert "MCP SDK rejected a malformed JSON-RPC message" in result.stderr


async def test_sanitized_logging_scope_is_restored():
    logger = logging.getLogger("client")
    original = logger.filters.copy()
    async with connect_stdio_tools(ToolRegistry(), "calc", SERVER):
        assert len(logger.filters) == len(original) + 1
    assert logger.filters == original


async def test_legacy_stdio_registration_accepts_client_keyword():
    assert StdioSetupError is MCPSetupError
    registry = ToolRegistry()
    parameters = StdioServerParameters(command=sys.executable, args=["-I", str(SERVER)])
    async with Client(stdio_client(parameters), cache=None) as client:
        await register_stdio_tools(registry, "calc", client=client)
        result = await ToolExecutor(registry).execute("calc__multiply", '{"a":6,"b":7}')
        assert result.success and result.data == {"result": 42}
