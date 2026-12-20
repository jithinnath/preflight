import asyncio
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context
from types import TracebackType

from httpx2 import AsyncClient, Response
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._stream_protocols import ReadStream
from mcp.shared.message import SessionMessage
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolRequest,
    ErrorData,
    JSONRPCError,
    ListToolsRequest,
)
from pydantic import BaseModel

from preflight.mcp import MCPSetupError, connection
from preflight.mcp.tools import MCPSession

_detached_workers: set[asyncio.Task[bool]] = set()


class _SanitizedReadStream:
    """Remove server error details before the SDK dispatcher records its span."""

    def __init__(self, stream: ReadStream[SessionMessage | Exception]) -> None:
        self._stream = stream

    @property
    def last_context(self) -> Context | None:
        return getattr(self._stream, "last_context", None)

    @staticmethod
    def _sanitize(item: SessionMessage | Exception) -> SessionMessage | Exception:
        if isinstance(item, Exception):
            return RuntimeError("MCP transport reported a stream error")
        message = item.message
        if isinstance(message, JSONRPCError):
            error = ErrorData(code=message.error.code, message="MCP server reported an error")
            return SessionMessage(message.model_copy(update={"error": error}), item.metadata)
        return item

    async def receive(self) -> SessionMessage | Exception:
        return self._sanitize(await self._stream.receive())

    async def aclose(self) -> None:
        await self._stream.aclose()

    def __aiter__(self) -> "_SanitizedReadStream":
        return self

    async def __anext__(self) -> SessionMessage | Exception:
        return self._sanitize(await self._stream.__anext__())

    async def __aenter__(self) -> "_SanitizedReadStream":
        await self._stream.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        return await self._stream.__aexit__(exc_type, exc_val, exc_tb)


class _HTTPSession:
    def __init__(self, session: ClientSession, transport: asyncio.Task[bool]) -> None:
        self._session = session
        self._transport = transport
        self._disconnected = False

    async def send_request[Result: BaseModel](
        self, request: ListToolsRequest | CallToolRequest, result_type: type[Result], /
    ) -> Result:
        if self._disconnected or self._transport.done():
            raise MCPError(code=CONNECTION_CLOSED, message="MCP connection closed")
        try:
            # The dispatcher wakes pending callers with CONNECTION_CLOSED when it exits.
            return await self._session.send_request(request, result_type)
        except MCPError as error:
            if error.code == CONNECTION_CLOSED:
                self._disconnected = True
            raise


@asynccontextmanager
async def connect_http(
    url: str, headers: dict[str, str], *, close_timeout: float | None = None
) -> AsyncGenerator[MCPSession]:
    session_id: str | None = None
    protocol_version: str | None = None
    initial_response_seen = False

    async def capture_session_id(response: Response) -> None:
        nonlocal initial_response_seen, session_id
        # Match the SDK's initialization response, before response-body parsing.
        if not initial_response_seen and response.request.method == "POST":
            initial_response_seen = True
            if response.is_success:
                session_id = response.headers.get("Mcp-Session-Id")

    with connection.sanitized_sdk_logging():
        try:
            # HTTPX opens connections on demand. Own the client before any I/O and
            # close it explicitly, including after partial SDK setup.
            client = AsyncClient(
                headers=headers,
                max_redirects=0,
                trust_env=False,
                timeout=10.0,
                event_hooks={"response": [capture_session_id]},
            )
        except Exception:
            client = None
        if client is None:
            raise MCPSetupError("Could not connect to the MCP server or register its tools.")

        ready: asyncio.Future[ClientSession | None] = asyncio.Future()
        stop = asyncio.Event()

        async def run_transport() -> bool:
            nonlocal protocol_version
            # The SDK owns task groups that must enter and exit on the same task.
            # SDK-originated cancellation stays on this side of the connection.
            async with AsyncExitStack() as stack:
                session: ClientSession | None = None
                try:
                    read, write = await stack.enter_async_context(
                        streamable_http_client(url, http_client=client, terminate_on_close=False)
                    )
                    opened = await stack.enter_async_context(
                        ClientSession(_SanitizedReadStream(read), write)
                    )
                    initialized = await opened.initialize()
                    protocol_version = initialized.protocol_version
                    session = opened
                except Exception:
                    # Setup errors can include response data. Publish only readiness.
                    session = None
                finally:
                    ready.set_result(session)
                if session is not None:
                    await stop.wait()
            return True

        async def terminate() -> bool:
            if session_id is None:
                return True
            termination_headers = {"Mcp-Session-Id": session_id}
            if protocol_version is not None:
                termination_headers["MCP-Protocol-Version"] = protocol_version
            async with client.stream(
                "DELETE", url, headers=termination_headers, follow_redirects=False
            ) as response:
                return response.status_code in {200, 204}

        transport = asyncio.create_task(_run_isolated(run_transport))
        try:
            try:
                async with asyncio.timeout(connection.CONNECT_TIMEOUT_SECONDS):
                    session = await asyncio.shield(ready)
            except TimeoutError:
                message = "MCP connection setup timed out."
            else:
                if session is not None:
                    yield _HTTPSession(session, transport)
                    return
                message = "Could not connect to the MCP server or register its tools."
            raise MCPSetupError(message)
        finally:
            if not ready.done():
                transport.cancel()
            stop.set()
            # The caller owns this header dict. The HTTP client has its own copy.
            headers.pop("Authorization", None)
            await _close_connection(
                transport, terminate, client, primary=sys.exception(), timeout=close_timeout
            )


async def _close_connection(
    transport: asyncio.Task[bool],
    terminate: Callable[[], Awaitable[bool]],
    client: AsyncClient,
    *,
    primary: BaseException | None,
    timeout: float | None,
) -> None:
    termination: asyncio.Task[bool] | None = None
    cancellation: asyncio.CancelledError | None = (
        primary if isinstance(primary, asyncio.CancelledError) else None
    )

    async def close_client() -> bool:
        # An uncooperative SDK worker may still hold this client after the deadline.
        client.headers.pop("Authorization", None)
        await client.aclose()
        return True

    async def terminate_if_active() -> bool:
        # The caller can be cancelled between task creation and its first instruction.
        return cancellation is not None or await terminate()

    async def cleanup() -> None:
        nonlocal termination
        budget = connection.CLOSE_TIMEOUT_SECONDS if timeout is None else timeout
        deadline = asyncio.get_running_loop().time() + budget
        try:
            if not await _finish_stage(transport, deadline, remaining_stages=3):
                print("Warning: Could not shut down the MCP SDK transport.", file=sys.stderr)
            if cancellation is None:
                termination = asyncio.create_task(_run_isolated(terminate_if_active))
                terminated = await _finish_stage(termination, deadline, remaining_stages=2)
                if not terminated and not (cancellation is not None and termination.cancelled()):
                    print("Warning: Could not terminate the GitHub MCP session.", file=sys.stderr)
        finally:
            closing = asyncio.create_task(_run_isolated(close_client))
            if not await _finish_stage(closing, deadline, remaining_stages=1):
                print("Warning: Could not close the MCP HTTP client.", file=sys.stderr)

    # Shield local cleanup from caller cancellation. Interrupt an active DELETE
    # so cancellation can progress to client closure without waiting for the server.
    cleanup_task = asyncio.create_task(cleanup())
    while not cleanup_task.done():
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError as error:
            if cleanup_task.cancelled():
                raise
            if cancellation is None:
                cancellation = error
                if termination is not None and not termination.done():
                    termination.cancel()
    cleanup_task.result()
    if cancellation is not None and primary is None:
        raise cancellation


async def _run_isolated(operation: Callable[[], Awaitable[bool]]) -> bool:
    # These are owned workers. Their failures and cancellations are stage outcomes.
    # The caller's task never runs SDK teardown or sees its exception chains.
    with connection.sanitized_sdk_logging():
        try:
            return await operation()
        except Exception:
            return False
        except BaseExceptionGroup as error:
            # SDK task groups can combine worker cancellation and ordinary errors.
            # Preserve control-flow exceptions such as KeyboardInterrupt.
            _, fatal = error.split((Exception, asyncio.CancelledError))
            if fatal is not None:
                raise fatal from None
            return False


async def _finish_stage(
    task: asyncio.Task[bool], deadline: float, *, remaining_stages: int
) -> bool:
    # Share the time left and reserve time to join a cancelled worker. A stalled
    # stage cannot consume the budget for later stages or extend the outer wait.
    loop = asyncio.get_running_loop()
    now = loop.time()
    budget = max(0.0, deadline - now) / remaining_stages
    stage_deadline = now + budget
    done, _ = await asyncio.wait({task}, timeout=budget * 0.8)
    if done:
        return not task.cancelled() and task.result()
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=max(0.0, stage_deadline - loop.time()))
    if done and not task.cancelled():
        task.result()
    elif not done:
        # Keep ownership until the dependency returns and consume its eventual outcome.
        _detached_workers.add(task)
        task.add_done_callback(_release_worker)
    return False


def _release_worker(task: asyncio.Task[bool]) -> None:
    _detached_workers.discard(task)
    if not task.cancelled():
        task.exception()
