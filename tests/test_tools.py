from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict

from preflight.tools.executor import ToolExecutor
from preflight.tools.models import Tool
from preflight.tools.registry import ToolRegistry


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str


@pytest.fixture
def registered_tool():
    handler = Mock(return_value={"echo": "hello"})
    tool = Tool("echo", "Repeat text", EchoInput, handler)
    registry = ToolRegistry()
    registry.register(tool)
    return registry, tool


def test_registry_lookup_definitions_and_duplicate_rejection(registered_tool):
    registry, tool = registered_tool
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


def test_executor_calls_handler_with_validated_arguments(registered_tool):
    registry, tool = registered_tool

    result = ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    tool.handler.assert_called_once_with(text="hello")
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
def test_executor_rejects_invalid_calls_without_echoing_inputs(
    registered_tool, name, arguments, code
):
    registry, tool = registered_tool

    result = ToolExecutor(registry).execute(name, arguments)

    tool.handler.assert_not_called()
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
def test_executor_contains_handler_failures(registered_tool, kind, code, retryable):
    registry, tool = registered_tool
    tool.handler.side_effect = kind("private exception detail")

    result = ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    assert not result.success
    assert result.error is not None and result.error.code == code
    assert result.error.retryable == retryable
    assert "private" not in result.model_dump_json()
    tool.handler.assert_called_once()


@pytest.mark.parametrize("output", [object(), "\ud800"])
def test_executor_contains_serialization_failures(registered_tool, output):
    registry, tool = registered_tool
    tool.handler.return_value = output

    result = ToolExecutor(registry).execute("echo", '{"text":"hello"}')

    assert not result.success
    assert result.error is not None and result.error.code == "EXECUTION_ERROR"
