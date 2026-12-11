import asyncio
import logging
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar

from preflight.mcp import MCPSetupError

CONNECT_TIMEOUT_SECONDS = 10
CLOSE_TIMEOUT_SECONDS = 15
_LOGGER = logging.getLogger(__name__)
_DIAGNOSTIC_SCOPE: ContextVar[logging.Filter | None] = ContextVar(
    "mcp_diagnostic_scope", default=None
)


class _SafeSDKDiagnostics(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if _DIAGNOSTIC_SCOPE.get() is not self:
            return True
        if record.levelno < logging.WARNING:
            return False
        message = "MCP SDK reported a connection or protocol diagnostic"
        if record.msg == "Failed to validate notification: %s":
            message = "MCP SDK rejected a malformed notification"
        elif record.msg == "Failed to parse JSONRPC message from server":
            message = "MCP SDK rejected a malformed JSON-RPC message"
        return logging.LogRecord(record.name, record.levelno, "", 0, message, (), None)


@contextmanager
def sanitized_sdk_logging() -> Generator[None]:
    # These are the emitting logger names in SDK 2.3.0, including its bare session logger.
    loggers = [
        logging.getLogger(name)
        for name in (
            "client",
            "mcp.client.stdio",
            "mcp.client.streamable_http",
            "mcp.client.client",
            "mcp.shared.dispatcher",
            "mcp.shared.direct_dispatcher",
            "mcp.shared.jsonrpc_dispatcher",
            "mcp.shared.tool_name_validation",
            "httpx2",
            "httpcore2.connection",
            "httpcore2.http11",
            "httpcore2.http2",
            "httpcore2.proxy",
            "httpcore2.socks",
        )
    ]
    diagnostic_filter = _SafeSDKDiagnostics()
    scope = _DIAGNOSTIC_SCOPE.set(diagnostic_filter)
    for logger in loggers:
        logger.addFilter(diagnostic_filter)
    try:
        yield
    finally:
        _DIAGNOSTIC_SCOPE.reset(scope)
        for logger in loggers:
            logger.removeFilter(diagnostic_filter)


@asynccontextmanager
async def manage_connection[Session](
    open_session: Callable[[AsyncExitStack], Awaitable[Session]],
) -> AsyncGenerator[Session]:
    with sanitized_sdk_logging():
        stack = AsyncExitStack()
        try:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    session = await open_session(stack)
            except TimeoutError:
                message = "MCP connection setup timed out."
            except Exception:
                message = "Could not connect to the MCP server or register its tools."
            else:
                yield session
                return
            raise MCPSetupError(message)
        finally:
            active_error = sys.exception()
            try:
                # Close with no active body exception so SDK task groups cannot wrap it.
                async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                    await stack.aclose()
            except Exception:
                close_failed = True
            else:
                close_failed = False
            if close_failed:
                if active_error is None:
                    raise MCPSetupError("Could not close the MCP server connection.")
                _LOGGER.warning("Could not close the MCP server connection.")


@contextmanager
def sanitize_discovery_errors() -> Generator[None]:
    try:
        yield
    except MCPSetupError:
        raise
    except Exception:
        message = "Could not connect to the MCP server or register its tools."
    else:
        return
    # Raise after the SDK exception is out of scope so there is no hidden context.
    raise MCPSetupError(message)
