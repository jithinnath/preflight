import asyncio
import logging
import os
import re
import sys
from collections.abc import AsyncGenerator, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path

from jsonschema.protocols import Validator
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import (
    REQUEST_TIMEOUT,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ListToolsRequest,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)
from mcp.types import Tool as MCPTool

from preflight.mcp.schema import MAX_TOOL_METADATA_BYTES, check_schema_complexity, metadata_size
from preflight.tools.models import Tool, ToolArguments, ToolHandler, ToolResult
from preflight.tools.registry import TOOL_NAME, ToolRegistry, compile_schema

_CONNECT_TIMEOUT_SECONDS = 10
_DISCOVERY_TIMEOUT_SECONDS = 10
_REQUEST_TIMEOUT_SECONDS = 10
_MAX_DISCOVERY_PAGES = 100
_MAX_DISCOVERED_TOOLS = 64
_MAX_CATALOG_BYTES = 128 * 1024
_MAX_CURSOR_BYTES = 1024
_MAX_RESULT_BYTES = 50_000
_MCP_TOOL_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")
_LOGGER = logging.getLogger(__name__)


class MCPSetupError(Exception):
    """A connection or discovery failure safe to display."""


class _SafeSDKDiagnostics(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if record.levelno < logging.WARNING:
            return False
        message = "MCP SDK reported a connection or protocol diagnostic"
        if record.msg == "Failed to validate notification: %s":
            message = "MCP SDK rejected a malformed notification"
        elif record.msg == "Failed to parse JSONRPC message from server":
            message = "MCP SDK rejected a malformed JSON-RPC message"
        return logging.LogRecord(record.name, record.levelno, "", 0, message, (), None)


@contextmanager
def _sanitized_sdk_logging() -> Generator[None]:
    # These are the emitting logger names in SDK 2.3.0, including its bare session logger.
    loggers = [
        logging.getLogger(name)
        for name in (
            "client",
            "mcp.client.stdio",
            "mcp.client.client",
            "mcp.shared.dispatcher",
            "mcp.shared.jsonrpc_dispatcher",
            "mcp.shared.tool_name_validation",
        )
    ]
    diagnostic_filter = _SafeSDKDiagnostics()
    for logger in loggers:
        logger.addFilter(diagnostic_filter)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(diagnostic_filter)


def _normalize_result(reply: CallToolResult) -> ToolResult:
    if reply.result_type != "complete":
        return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")
    if reply.is_error:
        return ToolResult.failure("MCP_TOOL_ERROR", "MCP server reported a tool failure")
    if reply.structured_content is not None or "structured_content" in reply.model_fields_set:
        data: object = reply.structured_content
    else:
        texts = [item.text for item in reply.content if isinstance(item, TextContent)]
        if reply.content and not texts:
            return ToolResult.failure(
                "MCP_UNSUPPORTED_CONTENT", "MCP response had no supported content"
            )
        data = "\n".join(texts) if texts else None

    result = ToolResult(success=True, data=data)
    if len(result.model_dump_json(warnings="error").encode("utf-8")) > _MAX_RESULT_BYTES:
        return ToolResult.failure("MCP_RESULT_TOO_LARGE", "MCP response exceeded the size limit")
    return result


def _tool_handler(
    client: Client, original_name: str, output_validator: Validator | None
) -> ToolHandler:
    async def execute(arguments: ToolArguments) -> ToolResult:
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                # Send one typed request. The SDK convenience methods can re-list or
                # resend, and validate output before the application size check.
                reply = await client.session.send_request(
                    CallToolRequest(
                        params=CallToolRequestParams(name=original_name, arguments=arguments)
                    ),
                    CallToolResult,
                )
                result = _normalize_result(reply)
                if result.success and output_validator is not None:
                    if "structured_content" not in reply.model_fields_set:
                        raise ValueError("MCP response omitted structured content")
                    output_validator.validate(reply.structured_content)
                return result
        except MCPError as error:
            if error.code == REQUEST_TIMEOUT:
                return ToolResult.failure("MCP_TIMEOUT", "MCP tool execution timed out")
            return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")
        except TimeoutError:
            return ToolResult.failure("MCP_TIMEOUT", "MCP tool execution timed out")
        except Exception:
            return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")

    return execute


async def _discover_tools(client: Client) -> list[MCPTool]:
    tools: list[MCPTool] = []
    remaining_bytes = _MAX_CATALOG_BYTES
    cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_MAX_DISCOVERY_PAGES):
        page = await client.session.send_request(
            ListToolsRequest(params=PaginatedRequestParams(cursor=cursor)),
            ListToolsResult,
        )
        if page.result_type != "complete":
            raise MCPSetupError("MCP tool discovery returned an unsupported response.")
        if len(tools) + len(page.tools) > _MAX_DISCOVERED_TOOLS:
            raise MCPSetupError("MCP tool discovery exceeded the tool count limit.")
        for tool in page.tools:
            remaining_bytes -= metadata_size(tool, min(remaining_bytes, MAX_TOOL_METADATA_BYTES))
            tools.append(tool)
        cursor = page.next_cursor
        if cursor is None:
            return tools
        metadata_size(cursor, _MAX_CURSOR_BYTES)
        if cursor in cursors:
            break
        cursors.add(cursor)
    raise MCPSetupError("MCP tool discovery did not finish within its pagination limits.")


def _aliases(registry: ToolRegistry, server_name: str, names: list[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    if len(set(names)) != len(names):
        raise ValueError("MCP tool already registered in catalog")
    for name in names:
        if not _MCP_TOOL_NAME.fullmatch(name):
            raise ValueError("Invalid MCP tool name")
        preferred = f"{server_name}__{name}"
        if not TOOL_NAME.fullmatch(preferred):
            continue
        existing = registry.get(preferred)
        if existing is None:
            aliases[name] = preferred
        elif existing.source == f"mcp:{server_name}":
            raise ValueError("MCP tool already registered")
    used = set(aliases.values())
    for name in sorted(set(names) - aliases.keys()):
        stem = f"{server_name}__{name.replace('.', '_')}"[:43]
        for attempt in range(_MAX_DISCOVERED_TOOLS + 1):
            digest = sha256(f"{server_name}/{name}/{attempt}".encode()).hexdigest()[:20]
            alias = f"{stem}_{digest}"
            if alias not in used and registry.get(alias) is None:
                aliases[name] = alias
                used.add(alias)
                break
        else:
            raise ValueError("Could not assign a unique MCP tool alias")
    return aliases


async def register_mcp_tools(registry: ToolRegistry, server_name: str, client: Client) -> None:
    """Discover and validate a catalog before publishing any of its tools."""
    if not TOOL_NAME.fullmatch(server_name):
        raise ValueError("Invalid MCP server alias")
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
            advertised = await _discover_tools(client)
    except TimeoutError:
        raise MCPSetupError("MCP tool discovery timed out.") from None
    except MCPError as error:
        if error.code == REQUEST_TIMEOUT:
            raise MCPSetupError("MCP tool discovery timed out.") from None
        raise

    aliases = _aliases(registry, server_name, [tool.name for tool in advertised])
    tools: list[Tool] = []
    for tool in advertised:
        check_schema_complexity(tool.input_schema)
        output_validator = None
        if tool.output_schema is not None:
            check_schema_complexity(tool.output_schema)
            output_validator = compile_schema(tool.output_schema)
        tools.append(
            Tool(
                name=aliases[tool.name],
                description=tool.description or "",
                input_schema=tool.input_schema,
                handler=_tool_handler(client, tool.name, output_validator),
                source=f"mcp:{server_name}",
                argument_byte_limit=_MAX_RESULT_BYTES,
            )
        )
    registry.register_all(tools)


@asynccontextmanager
async def connect_stdio_tools(
    registry: ToolRegistry, server_name: str, script: Path
) -> AsyncGenerator[None, None]:
    """Start a user-selected server and keep its tools connected for one analysis."""
    with _sanitized_sdk_logging(), Path(os.devnull).open("w", encoding="utf-8") as stderr:
        stack = AsyncExitStack()
        try:
            try:
                script = script.resolve(strict=True)
                if not script.is_file():
                    raise ValueError("Expected a server script file")
                params = StdioServerParameters(command=sys.executable, args=["-I", str(script)])
                async with asyncio.timeout(_CONNECT_TIMEOUT_SECONDS):
                    client = await stack.enter_async_context(
                        Client(
                            stdio_client(params, errlog=stderr),
                            cache=None,
                        )
                    )
                await register_mcp_tools(registry, server_name, client)
            except TimeoutError:
                raise MCPSetupError("MCP connection setup timed out.") from None
            except MCPSetupError:
                raise
            except Exception:
                raise MCPSetupError(
                    "Could not connect to the MCP server or register its tools."
                ) from None
            yield
        finally:
            active_error = sys.exception()
            try:
                # Close with no active body exception so SDK task groups cannot wrap it.
                await stack.aclose()
            except Exception:
                if active_error is None:
                    raise MCPSetupError("Could not close the MCP server connection.") from None
                _LOGGER.warning("Could not close the MCP server connection.")
