"""Observe the serialized SSE bytes handed to the HTTP server."""

import json
import logging
from itertools import islice
from typing import cast

from a2a.types import TaskState
from starlette.types import Message

from preflight.diagnostics import elapsed_ms, event, identifier

_MAX_FRAMES = 32
_MAX_FRAME_BYTES = 256 * 1024
_MAX_PARTS = 8
_RESULT_FIELDS = ("task", "statusUpdate", "artifactUpdate", "message")
_TASK_STATES = frozenset(TaskState.keys())
_MEDIA_TYPES = ("text/markdown", "text/plain", "application/json")


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _known(value: object, allowed: tuple[str, ...] | frozenset[str]) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in allowed else "other"


def _id(value: object) -> str | None:
    if isinstance(value, str) and len(value) > 1024:
        return None
    return identifier(value)


def _part_shapes(value: object) -> dict[str, object]:
    parts = cast("list[object]", value) if isinstance(value, list) else []
    shapes: list[dict[str, object]] = []
    for part in islice(parts, _MAX_PARTS):
        fields = _object(part)
        text = fields.get("text")
        shapes.append(
            {
                "content_fields": [key for key in ("text", "data", "raw", "url") if key in fields],
                "media_type": _known(fields.get("mediaType"), _MEDIA_TYPES),
                "text_chars": len(text) if isinstance(text, str) else None,
                "has_metadata": "metadata" in fields,
            }
        )
    return {"part_count": len(parts), "parts": shapes}


def _frame_shape(body: bytes) -> dict[str, object]:
    if len(body) > _MAX_FRAME_BYTES:
        return {"shape": "over_limit"}
    if body.endswith(b"\r\n\r\n"):
        separator, framing = b"\r\n", "crlf"
    elif body.endswith(b"\n\n"):
        separator, framing = b"\n", "lf"
    else:
        return {"shape": "incomplete_or_unknown"}
    # The current SDK sends one SSE event per ASGI body. Report a different layout
    # without treating it as a single JSON-RPC envelope.
    lines = body.split(separator + separator)
    if len(lines) != 2:
        return {"shape": "multiple_events", "framing": framing}
    fields = lines[0].split(separator)
    details: dict[str, object] = {
        "framing": framing,
        "event_name": "error"
        if b"event: error" in fields
        else "other"
        if any(line.startswith(b"event:") for line in fields)
        else None,
        "has_sse_id": any(line.startswith(b"id:") for line in fields),
    }
    data = b"\n".join(line[5:].removeprefix(b" ") for line in fields if line.startswith(b"data:"))
    try:
        decoded: object = json.loads(data)
    except (ValueError, RecursionError):
        return details | {"shape": "invalid_json"}
    envelope = _object(decoded)
    result = _object(envelope.get("result"))
    kinds = [kind for kind in _RESULT_FIELDS if kind in result]
    details.update(
        shape="rpc",
        jsonrpc_2_0=envelope.get("jsonrpc") == "2.0",
        request_id=_id(envelope.get("id")),
        has_error="error" in envelope,
        result_fields=kinds,
    )
    if len(kinds) != 1:
        return details
    kind = kinds[0]
    item = _object(result[kind])
    status = _object(item.get("status"))
    message = item if kind == "message" else _object(status.get("message"))
    artifact = _object(item.get("artifact"))
    details.update(
        task_id=_id(item.get("id" if kind == "task" else "taskId")),
        context_id=_id(item.get("contextId")),
        state=_known(status.get("state"), _TASK_STATES),
        has_history="history" in item,
        has_metadata="metadata" in item,
        has_legacy_final="final" in item,
    )
    if message:
        details["message"] = {
            "message_id": _id(message.get("messageId")),
            "task_id": _id(message.get("taskId")),
            "context_id": _id(message.get("contextId")),
            "role": _known(message.get("role"), ("ROLE_AGENT", "ROLE_USER")),
            "has_metadata": "metadata" in message,
            **_part_shapes(message.get("parts")),
        }
    if artifact:
        details["artifact"] = {
            "artifact_id": _id(artifact.get("artifactId")),
            "last_chunk": item.get("lastChunk") is True,
            **_part_shapes(artifact.get("parts")),
        }
    return details


class WireDiagnostics:
    def __init__(self, started: float) -> None:
        self.started = started
        self.streaming = False
        self.response_end_started = False
        self.response_end_sent = False
        self.disconnect_stage: str | None = None
        self.frames = 0
        self.comments = 0
        self.body_bytes = 0

    def sending(self, message: Message) -> None:
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            self.response_end_started = True

    def disconnected(self) -> None:
        # Uvicorn can return http.disconnect as soon as a response ends normally.
        if self.disconnect_stage is None:
            self.disconnect_stage = (
                "during_or_after_response_end"
                if self.response_end_started
                else "before_response_end"
            )

    def sent(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = {name.lower(): value for name, value in message.get("headers", [])}
            content_type = headers.get(b"content-type", b"").lower()
            self.streaming = content_type.partition(b";")[0].strip() == b"text/event-stream"
            event(
                "wire.response_start",
                status=message["status"],
                elapsed_ms=elapsed_ms(self.started),
                content_type=_known(
                    content_type.decode("latin-1") if content_type else None,
                    ("text/event-stream", "text/event-stream; charset=utf-8", "application/json"),
                ),
                cache_control=_known(
                    headers.get(b"cache-control", b"").decode("latin-1") or None,
                    ("no-store", "no-cache"),
                ),
                keep_alive=headers.get(b"connection") == b"keep-alive",
                x_accel_buffering_disabled=headers.get(b"x-accel-buffering") == b"no",
                content_length_present=b"content-length" in headers,
                content_encoding_present=b"content-encoding" in headers,
                transfer_encoding_present=b"transfer-encoding" in headers,
            )
        elif message["type"] == "http.response.body":
            self.response_end_sent = not message.get("more_body", False)
            body = cast("bytes", message.get("body", b""))
            self.body_bytes += len(body)
            if not self.streaming or not body:
                return
            if (
                len(body) <= _MAX_FRAME_BYTES
                and body.startswith(b":")
                and body.count(b"\n") == 2
                and body.endswith((b"\n\n", b"\r\n\r\n"))
            ):
                self.comments += 1
                return
            self.frames += 1
            if self.frames <= _MAX_FRAMES:
                event(
                    "wire.sse_frame",
                    level=logging.INFO,
                    index=self.frames,
                    frame_bytes=len(body),
                    elapsed_ms=elapsed_ms(self.started),
                    **_frame_shape(body),
                )

    def finished(self, outcome: str) -> None:
        event(
            "wire.response_end",
            elapsed_ms=elapsed_ms(self.started),
            outcome=outcome,
            response_end_sent=self.response_end_sent,
            disconnect_stage=self.disconnect_stage,
            body_bytes=self.body_bytes,
            comment_frames=self.comments,
            data_frames=self.frames,
            frames_omitted=max(0, self.frames - _MAX_FRAMES),
        )
