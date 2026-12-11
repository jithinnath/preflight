import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from preflight.mcp import MCPSetupError as MCPSetupError
from preflight.mcp.connection import manage_connection, sanitize_discovery_errors
from preflight.mcp.tools import MCPSession
from preflight.mcp.tools import register_mcp_tools as _register_mcp_tools
from preflight.tools.registry import ToolRegistry


async def register_mcp_tools(
    registry: ToolRegistry, server_name: str, client: Client | MCPSession
) -> None:
    """Register tools from an entered SDK Client or from its session."""
    session = client.session if isinstance(client, Client) else client
    await _register_mcp_tools(registry, server_name, session)


@asynccontextmanager
async def connect_stdio(script: Path) -> AsyncGenerator[ClientSession]:
    async def open_session(stack: AsyncExitStack) -> ClientSession:
        resolved = script.resolve(strict=True)
        if not resolved.is_file():
            raise ValueError("Expected a server script file")
        params = StdioServerParameters(command=sys.executable, args=["-I", str(resolved)])
        client = await stack.enter_async_context(
            Client(stdio_client(params, errlog=stderr), cache=None)
        )
        return client.session

    with Path(os.devnull).open("w", encoding="utf-8") as stderr:
        async with manage_connection(open_session) as session:
            yield session


@asynccontextmanager
async def connect_stdio_tools(
    registry: ToolRegistry, server_name: str, script: Path
) -> AsyncGenerator[None]:
    """Start a user-selected server and keep its tools connected for one analysis."""
    async with connect_stdio(script) as session:
        with sanitize_discovery_errors():
            await _register_mcp_tools(registry, server_name, session)
        yield
