import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
from itertools import islice
from time import monotonic
from typing import cast
from uuid import uuid4

from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.types import Message as A2AMessage
from a2a.types import Part
from google.protobuf.struct_pb2 import Struct, Value
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from preflight.a2a.wire_diagnostics import WireDiagnostics
from preflight.diagnostics import (
    elapsed_ms,
    event,
    exception_type,
    identifier,
    logger,
    request_trace,
)

_PART_FIELDS = frozenset(
    name for field in Part.DESCRIPTOR.fields for name in (field.name, field.json_name)
) | {"kind", "type", "file"}
_PART_TYPES = frozenset({"text", "data", "raw", "url", "file"})
_MAX_LOGGED_PARTS = 32
_MAX_FIELDS = 32
_MAX_PATH_DEPTH = 4
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
type FieldPath = tuple[str | int, ...]


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


class DiagnosticRequest(Request):
    async def json(self) -> object:
        # Observe the SDK's own body read, including fields discarded by protobuf.
        try:
            body: object = await super().json()
        except (ValueError, RecursionError) as exc:
            event("rpc.request", method=None, request_id=None, exception_type=exception_type(exc))
            raise

        if not logger.isEnabledFor(logging.INFO):
            return body
        envelope = _object(body)
        method = envelope.get("method")
        known_method = isinstance(method, str) and method in JsonRpcDispatcher.METHOD_TO_MODEL
        params = _object(envelope.get("params"))
        message = _object(params.get("message"))
        event(
            "rpc.request",
            method=method if known_method else "unknown",
            request_id=identifier(envelope.get("id")),
            message_id=identifier(message.get("messageId", message.get("message_id"))),
            task_id=identifier(message.get("taskId", message.get("task_id", params.get("id")))),
            context_id=identifier(
                message.get("contextId", message.get("context_id", params.get("contextId")))
            ),
        )
        if logger.isEnabledFor(logging.DEBUG) and method in ("SendMessage", "SendStreamingMessage"):
            _log_part_shapes(message.get("parts"))
        return body


def _log_part_shapes(parts: object) -> None:
    shapes: Counter[tuple[tuple[str, ...], int, str]] = Counter()
    if isinstance(parts, list):
        for part in cast("list[object]", parts):
            fields_by_name = _object(part)
            if not fields_by_name and not isinstance(part, dict):
                shapes[(), 0, "non_object"] += 1
                continue
            keys = fields_by_name.keys()
            fields = tuple(sorted(_PART_FIELDS.intersection(keys)))
            shapes[fields, len(keys) - len(fields), "object"] += 1
    event(
        "message.parts",
        level=logging.DEBUG,
        container="array"
        if isinstance(parts, list)
        else "missing"
        if parts is None
        else "non_array",
        count=sum(shapes.values()),
        shapes=[
            {
                "count": count,
                "shape": shape,
                "types": sorted(_PART_TYPES.intersection(fields)),
                "fields": fields,
                "unknown_field_count": unknown,
            }
            for (fields, unknown, shape), count in shapes.items()
        ],
    )


def _safe_field_name(name: str) -> bool:
    return len(name) <= 64 and _FIELD_NAME.fullmatch(name) is not None


def _metadata_fields(metadata: Struct) -> dict[str, object]:
    names = sorted(name for name in islice(metadata.fields, _MAX_FIELDS) if _safe_field_name(name))
    return {
        "metadata_fields": names,
        "metadata_fields_omitted": len(metadata.fields) - len(names),
    }


def _data_fields(data: Value) -> dict[str, object]:
    paths: list[FieldPath] = []
    remaining = _MAX_FIELDS
    omitted = False

    def visit(value: Value, path: FieldPath) -> None:
        nonlocal remaining, omitted
        kind = value.WhichOneof("kind")
        children: Iterable[tuple[str | int, Value]]
        if kind == "struct_value":
            children = value.struct_value.fields.items()
        elif kind == "list_value":
            children = enumerate(value.list_value.values)
        else:
            return

        for segment, child in children:
            if not remaining or len(path) == _MAX_PATH_DEPTH:
                omitted = True
                break
            remaining -= 1
            child_path = (*path, segment)
            if isinstance(segment, str):
                if not _safe_field_name(segment):
                    omitted = True
                    continue
                paths.append(child_path)
            visit(child, child_path)

    visit(data, ())
    return {"data_field_paths": paths, "data_fields_omitted": omitted}


def log_message_structure(message: A2AMessage) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return

    variants: set[str | None] = set()
    for part in message.parts:
        variants.add(part.WhichOneof("content"))
        if {"text", "data"} <= variants:
            break
    event(
        "message.protobuf",
        level=logging.DEBUG,
        part_count=len(message.parts),
        parts_omitted=max(0, len(message.parts) - _MAX_LOGGED_PARTS),
        mixed_text_and_data={"text", "data"} <= variants,
        **_metadata_fields(message.metadata),
    )
    for index, part in enumerate(islice(message.parts, _MAX_LOGGED_PARTS)):
        variant = part.WhichOneof("content")
        details: dict[str, object] = _metadata_fields(part.metadata)
        if variant == "text":
            details.update(
                text_length=len(part.text), text_blank=not part.text or part.text.isspace()
            )
        elif variant == "data":
            details.update(_data_fields(part.data))
        event(
            "message.protobuf_part",
            level=logging.DEBUG,
            part_index=index,
            content_variant=variant,
            **details,
        )


def _log_rpc_error(payload: bytes) -> None:
    try:
        decoded: object = json.loads(payload)
    except (ValueError, RecursionError):
        return
    error = _object(_object(decoded).get("error"))
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        event(
            "rpc.error",
            level=logging.WARNING,
            code=code,
            request_id=identifier(_object(decoded).get("id")),
        )


class A2ADiagnosticsMiddleware:
    def __init__(self, app: ASGIApp, *, wire_diagnostics: bool = False) -> None:
        self.app = app
        self.wire_diagnostics = wire_diagnostics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            trace = request_trace.set(uuid4().hex)
            try:
                await self.app(scope, receive, send)
            except Exception as exc:
                event("server.exception", level=logging.ERROR, exception_type=exception_type(exc))
                raise
            finally:
                request_trace.reset(trace)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        trace = request_trace.set(uuid4().hex)
        started = monotonic()
        status = None
        outcome = "returned"
        content_type = b""
        is_rpc = scope["method"] == "POST" and scope["path"] == "/"
        wire = (
            WireDiagnostics(started)
            if self.wire_diagnostics and is_rpc and logger.isEnabledFor(logging.INFO)
            else None
        )

        async def observe_receive() -> Message:
            message = await receive()
            if wire is not None and message["type"] == "http.disconnect":
                wire.disconnected()
            return message

        async def observe(message: Message) -> None:
            nonlocal status, content_type
            if message["type"] == "http.response.start":
                status = int(message["status"])
                content_type = dict(message.get("headers", [])).get(b"content-type", b"")
            elif (
                is_rpc
                and message["type"] == "http.response.body"
                and logger.isEnabledFor(logging.WARNING)
            ):
                body = cast("bytes", message.get("body", b""))
                if (
                    content_type == b"application/json"
                    and not message.get("more_body")
                    and b'"error"' in body
                ):
                    _log_rpc_error(body)
                elif content_type.startswith(b"text/event-stream") and body.startswith(
                    b"event: error\r\n"
                ):
                    # The SDK emits one SSE event per ASGI frame. Inspect only error events.
                    data = b"\n".join(
                        line[6:] for line in body.split(b"\r\n") if line.startswith(b"data: ")
                    )
                    _log_rpc_error(data)
            if wire is not None:
                wire.sending(message)
            await send(message)
            if wire is not None:
                wire.sent(message)

        try:
            await self.app(scope, observe_receive if wire is not None else receive, observe)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = "failed"
            event("http.exception", level=logging.ERROR, exception_type=exception_type(exc))
            raise
        finally:
            if wire is not None:
                wire.finished(outcome)
            event(
                "http.request_finished",
                status=status,
                outcome=outcome,
                duration_ms=elapsed_ms(started),
            )
            request_trace.reset(trace)


class _SafeSDKLogging(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if request_trace.get() is None:
            return True
        if record.exc_info and record.exc_info[1] is not None:
            event(
                "sdk.exception",
                level=logging.WARNING,
                exception_type=exception_type(record.exc_info[1]),
            )
        return False


_sdk_filter = _SafeSDKLogging()


def protect_sdk_logs() -> None:
    # Logger filters are attached to the emitters because they are not inherited.
    namespaces = {"a2a", "sse_starlette", "openai", "httpx", "httpx2", "httpcore", "httpcore2"}
    for name, sdk_logger in logging.root.manager.loggerDict.copy().items():
        if name.partition(".")[0] in namespaces and isinstance(sdk_logger, logging.Logger):
            sdk_logger.addFilter(_sdk_filter)


class UvicornExceptionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # LifespanOn.send logs the formatted exception as a string. Middleware
        # emits a type-only record for lifespan and HTTP exceptions.
        return record.exc_info is None and not (
            record.name == "uvicorn.error" and record.module == "on" and record.funcName == "send"
        )
