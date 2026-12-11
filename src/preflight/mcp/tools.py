import asyncio
import re
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from typing import Protocol

from jsonschema.protocols import Validator
from mcp import MCPError
from mcp.types import (
    CONNECTION_CLOSED,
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
from pydantic import BaseModel

from preflight.mcp import MCPSetupError
from preflight.mcp.schema import MAX_TOOL_METADATA_BYTES, check_schema_complexity, metadata_size
from preflight.tools.models import Tool, ToolArguments, ToolHandler, ToolPurpose, ToolResult
from preflight.tools.registry import TOOL_NAME, ToolRegistry, compile_schema

_DISCOVERY_TIMEOUT_SECONDS = 10
_REQUEST_TIMEOUT_SECONDS = 10
_MAX_DISCOVERY_PAGES = 100
_MAX_DISCOVERED_TOOLS = 64
_MAX_CATALOG_BYTES = 128 * 1024
_MAX_CURSOR_BYTES = 1024
_MAX_RESULT_BYTES = 50_000
_MCP_TOOL_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")


class MCPSession(Protocol):
    async def send_request[Result: BaseModel](
        self, request: ListToolsRequest | CallToolRequest, result_type: type[Result], /
    ) -> Result: ...


def _normalize_content(reply: CallToolResult) -> ToolResult:
    if reply.structured_content is not None or "structured_content" in reply.model_fields_set:
        data: object = reply.structured_content
    else:
        texts = [item.text for item in reply.content if isinstance(item, TextContent)]
        if reply.content and not texts:
            return ToolResult.failure(
                "MCP_UNSUPPORTED_CONTENT", "MCP response had no supported content"
            )
        data = "\n".join(texts) if texts else None

    return ToolResult(success=True, data=data)


def _normalize_result(
    reply: CallToolResult, normalize_content: Callable[[CallToolResult], ToolResult]
) -> ToolResult:
    if reply.result_type != "complete":
        return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")
    if reply.is_error:
        return ToolResult.failure("MCP_TOOL_ERROR", "MCP server reported a tool failure")
    result = normalize_content(reply)
    if (
        result.success
        and len(result.model_dump_json(warnings="error").encode()) > _MAX_RESULT_BYTES
    ):
        return ToolResult.failure("MCP_RESULT_TOO_LARGE", "MCP response exceeded the size limit")
    return result


def _tool_handler(
    session: MCPSession,
    original_name: str,
    output_validator: Validator | None,
    normalize_content: Callable[[CallToolResult], ToolResult],
) -> ToolHandler:
    async def execute(arguments: ToolArguments) -> ToolResult:
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                # Send one typed request. The SDK convenience methods can re-list or
                # resend, and validate output before the application size check.
                reply = await session.send_request(
                    CallToolRequest(
                        params=CallToolRequestParams(name=original_name, arguments=arguments)
                    ),
                    CallToolResult,
                )
                result = _normalize_result(reply, normalize_content)
                if result.success and output_validator is not None:
                    if "structured_content" not in reply.model_fields_set:
                        raise ValueError("MCP response omitted structured content")
                    output_validator.validate(reply.structured_content)
                return result
        except MCPError as error:
            if error.code == REQUEST_TIMEOUT:
                return ToolResult.failure("MCP_TIMEOUT", "MCP tool execution timed out")
            if error.code == CONNECTION_CLOSED:
                return ToolResult.failure("MCP_CONNECTION_CLOSED", "MCP connection closed")
            return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")
        except TimeoutError:
            return ToolResult.failure("MCP_TIMEOUT", "MCP tool execution timed out")
        except Exception:
            return ToolResult.failure("MCP_PROTOCOL_ERROR", "MCP tool request failed")

    return execute


async def _discover_tools(session: MCPSession) -> list[MCPTool]:
    tools: list[MCPTool] = []
    remaining_bytes = _MAX_CATALOG_BYTES
    cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_MAX_DISCOVERY_PAGES):
        page = await session.send_request(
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


async def register_mcp_tools(
    registry: ToolRegistry,
    server_name: str,
    session: MCPSession,
    *,
    select_tools: Callable[[list[MCPTool]], list[MCPTool]] | None = None,
    wrap_handler: Callable[[str, ToolHandler], ToolHandler] | None = None,
    normalize_content: Callable[[str, CallToolResult], ToolResult] | None = None,
    purpose: ToolPurpose = ToolPurpose.GENERAL,
) -> None:
    """Discover and validate a catalog before publishing any of its tools."""
    if not TOOL_NAME.fullmatch(server_name):
        raise ValueError("Invalid MCP server alias")
    advertised = None
    discovery_error = "Could not connect to the MCP server or register its tools."
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
            advertised = await _discover_tools(session)
    except TimeoutError:
        discovery_error = "MCP tool discovery timed out."
    except MCPError as error:
        if error.code == REQUEST_TIMEOUT:
            discovery_error = "MCP tool discovery timed out."
    if advertised is None:
        raise MCPSetupError(discovery_error)

    if select_tools is not None:
        advertised = select_tools(advertised)
    aliases = _aliases(registry, server_name, [tool.name for tool in advertised])
    tools: list[Tool] = []
    for tool in advertised:
        check_schema_complexity(tool.input_schema)
        output_validator = None
        if tool.output_schema is not None:
            check_schema_complexity(tool.output_schema)
            output_validator = compile_schema(tool.output_schema)
        normalize = (
            _normalize_content
            if normalize_content is None
            else partial(normalize_content, tool.name)
        )
        handler = _tool_handler(session, tool.name, output_validator, normalize)
        if wrap_handler is not None:
            handler = wrap_handler(tool.name, handler)
        tools.append(
            Tool(
                name=aliases[tool.name],
                description=tool.description or "",
                input_schema=tool.input_schema,
                handler=handler,
                purpose=purpose,
                source=f"mcp:{server_name}",
                argument_byte_limit=_MAX_RESULT_BYTES,
            )
        )
    registry.register_all(tools)
