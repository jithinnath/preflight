from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ConfigDict

from preflight.tools.executor import ToolExecutor
from preflight.tools.models import Tool, ToolResult
from preflight.tools.registry import ToolRegistry


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str


@pytest.fixture
def registered_tool():
    handler = AsyncMock(return_value=ToolResult(success=True, data={"echo": "hello"}))
    tool = Tool("echo", "Repeat text", EchoInput.model_json_schema(), handler)
    registry = ToolRegistry()
    registry.register(tool)
    return registry, tool, handler


def test_registry_lookup_definitions_and_duplicate_rejection(registered_tool):
    registry, tool, _ = registered_tool
    assert registry.get("echo") is tool
    assert registry.get("other") is None
    assert registry.get_definitions() == [
        {
            "type": "function",
            "function": {
                "name": "echo",
                "description": "Repeat text",
                "parameters": EchoInput.model_json_schema(),
            },
        }
    ]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(tool)


@pytest.mark.anyio
async def test_executor_calls_handler_with_validated_arguments(registered_tool):
    registry, _, handler = registered_tool

    result = await ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    handler.assert_awaited_once_with({"text": "hello"})
    assert result.success and result.error is None
    assert result.data == {"echo": "hello"}


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("secret-unknown-tool", "{}", "UNKNOWN_TOOL"),
        ("echo", "secret-invalid-json", "INVALID_ARGUMENTS"),
        ("echo", '["secret"]', "INVALID_ARGUMENTS"),
        ("echo", '{"text":2}', "INVALID_ARGUMENTS"),
        ("echo", '{"text":"hello","secret-extra-key":1}', "INVALID_ARGUMENTS"),
    ],
)
@pytest.mark.anyio
async def test_executor_rejects_invalid_calls_without_echoing_inputs(
    registered_tool, name, arguments, code
):
    registry, _, handler = registered_tool

    result = await ToolExecutor(registry).execute(name, arguments)

    handler.assert_not_called()
    assert not result.success
    assert result.error is not None and result.error.code == code
    assert "secret" not in result.model_dump_json()


@pytest.mark.parametrize(
    ("kind", "code", "retryable"),
    [
        (FileNotFoundError, "FILE_NOT_FOUND", False),
        (PermissionError, "ACCESS_DENIED", False),
        (TimeoutError, "TIMEOUT", True),
        (RuntimeError, "EXECUTION_ERROR", False),
    ],
)
@pytest.mark.anyio
async def test_executor_contains_handler_failures(registered_tool, kind, code, retryable):
    registry, _, handler = registered_tool
    handler.side_effect = kind("private exception detail")

    result = await ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    assert not result.success
    assert result.error is not None and result.error.code == code
    assert result.error.retryable == retryable
    assert "private" not in result.model_dump_json()
    handler.assert_awaited_once()


@pytest.mark.parametrize("output", [object(), "\ud800"])
@pytest.mark.anyio
async def test_executor_contains_serialization_failures(registered_tool, output):
    registry, _, handler = registered_tool
    handler.return_value = ToolResult(success=True, data=output)

    result = await ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    assert not result.success
    assert result.error is not None and result.error.code == "EXECUTION_ERROR"


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "not-a-type"}, "Invalid tool input schema"),
        ({"$schema": []}, "Invalid tool input schema dialect"),
        ({"$schema": "https://example.invalid/schema"}, "Unsupported tool input schema dialect"),
    ],
)
def test_registry_rejects_invalid_schema(schema, message):
    registry = ToolRegistry()
    with pytest.raises(ValueError, match=message):
        registry.register(Tool("invalid", "Invalid", schema, AsyncMock()))
    assert registry.get("invalid") is None


@pytest.mark.anyio
async def test_unresolved_schema_references_fail_offline(monkeypatch):
    retrieve = AsyncMock(side_effect=AssertionError("unexpected network access"))
    monkeypatch.setattr("urllib.request.urlopen", retrieve)
    registry = ToolRegistry()
    handler = AsyncMock()
    registry.register(Tool("external", "Ref", {"$ref": "https://example.invalid/schema"}, handler))

    result = await ToolExecutor(registry).execute("external", "{}")

    assert result.error is not None and result.error.code == "INVALID_TOOL_SCHEMA"
    handler.assert_not_called()
    retrieve.assert_not_called()


@pytest.mark.anyio
async def test_local_pydantic_validation_and_normalization():
    from pydantic import ValidationInfo, field_validator

    class NormalizedInput(BaseModel):
        text: str
        directory: str = "."

        @field_validator("text")
        @classmethod
        def normalize(cls, value: str, info: ValidationInfo) -> str:
            assert info.mode == "json"
            if not value.strip():
                raise ValueError("private validator detail")
            return value.strip().upper()

    received = []

    def operation(value: NormalizedInput):
        received.append(value)
        return value.model_dump()

    registry = ToolRegistry()
    registry.register(Tool.from_pydantic("normalize", "Normalize", NormalizedInput, operation))
    executor = ToolExecutor(registry)

    invalid = await executor.execute("normalize", '{"text":"  "}')
    assert invalid.error is not None and invalid.error.code == "INVALID_ARGUMENTS"
    assert "private" not in invalid.model_dump_json()
    assert not received
    result = await executor.execute("normalize", '{"text":" hello "}')
    assert result.data == {"text": "HELLO", "directory": "."}
    assert received == [NormalizedInput.model_construct(text="HELLO")]


@pytest.mark.parametrize("target", ["private-schema-detail", 3, None, [], {"type": "invalid"}])
@pytest.mark.anyio
async def test_malformed_reference_targets_are_schema_errors(target):
    registry = ToolRegistry()
    handler = AsyncMock()
    registry.register(Tool("ref", "Ref", {"$ref": "#/default", "default": target}, handler))

    result = await ToolExecutor(registry).execute("ref", "{}")

    assert result.error is not None and result.error.code == "INVALID_TOOL_SCHEMA"
    assert "private" not in result.model_dump_json()
    handler.assert_not_called()


@pytest.mark.anyio
async def test_unexpected_validator_failure_is_sanitized(monkeypatch, registered_tool):
    registry, _, handler = registered_tool

    def fail(*_):
        raise RuntimeError("private validator failure")

    monkeypatch.setattr("jsonschema.Draft202012Validator.validate", fail)
    result = await ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    assert result.error is not None and result.error.code == "INVALID_TOOL_SCHEMA"
    assert "private" not in result.model_dump_json()
    handler.assert_not_called()
