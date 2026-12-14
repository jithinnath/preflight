"""Structured diagnostics shared by the A2A entry point and analysis runtime."""

import hmac
import json
import logging
from contextvars import ContextVar
from secrets import token_bytes
from time import monotonic

logger = logging.getLogger("preflight.diagnostics")
request_trace: ContextVar[str | None] = ContextVar("preflight_request_trace", default=None)
task_trace: ContextVar[str | None] = ContextVar("preflight_task_trace", default=None)
_ID_KEY = token_bytes(32)


def identifier(value: object) -> str | None:
    # A caller can place arbitrary text in any protocol identifier.
    if isinstance(value, str) and value:
        encoded = b"str:" + value.encode("utf-8", errors="surrogatepass")
    elif isinstance(value, int) and not isinstance(value, bool):
        encoded = b"int:" + str(value).encode("ascii")
    else:
        return None
    return hmac.digest(_ID_KEY, encoded, "sha256").hex()[:24]


def elapsed_ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 3)


def event(name: str, /, *, level: int = logging.INFO, **fields: object) -> None:
    if logger.isEnabledFor(level):
        logger.log(
            level,
            json.dumps(
                {
                    "event": name,
                    "level": logging.getLevelName(level),
                    "trace_id": request_trace.get(),
                    "task_id": task_trace.get(),
                    **fields,
                },
                separators=(",", ":"),
            ),
        )


def exception_type(exc: BaseException) -> str:
    # Exception messages, traceback frames, and arguments may contain customer data.
    return type(exc).__name__
