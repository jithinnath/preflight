import re
from collections.abc import Iterable
from copy import deepcopy
from typing import cast

from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from openai.types.chat import ChatCompletionFunctionToolParam
from referencing import Registry
from referencing.jsonschema import UnknownDialect, specification_with

from preflight.tools.models import Tool, ToolArguments

TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


class InvalidToolSchema(Exception):
    """The tool schema could not be evaluated safely."""


def compile_schema(schema: dict[str, object]) -> Validator:
    try:
        if "$schema" in schema:
            dialect = schema["$schema"]
            if not isinstance(dialect, str):
                raise ValueError("Invalid tool input schema dialect")
            specification_with(dialect)
        validator_class = validator_for(schema)
        validator_class.check_schema(schema)
    except UnknownDialect:
        raise ValueError("Unsupported tool input schema dialect") from None
    except (SchemaError, RecursionError):
        raise ValueError("Invalid tool input schema") from None
    # Keep resolution offline, including for legacy JSON Schema dialects.
    return validator_class(schema, registry=Registry())


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[Tool, Validator]] = {}

    def register(self, tool: Tool) -> None:
        self.register_all([tool])

    def register_all(self, tools: Iterable[Tool]) -> None:
        pending: dict[str, tuple[Tool, Validator]] = {}
        for tool in tools:
            if not TOOL_NAME.fullmatch(tool.name):
                raise ValueError("Tool name must match [A-Za-z0-9_-]{1,64}")
            if tool.name in self._tools or tool.name in pending:
                raise ValueError(f"Tool already registered: {tool.name}")
            pending[tool.name] = (tool, compile_schema(deepcopy(tool.input_schema)))
        self._tools.update(pending)

    def get(self, name: str) -> Tool | None:
        entry = self._tools.get(name)
        return entry[0] if entry is not None else None

    def validate_arguments(self, name: str, arguments: ToolArguments) -> bool:
        validator = self._tools[name][1]
        try:
            validator.validate(arguments)
        except ValidationError:
            return False
        except Exception:
            raise InvalidToolSchema("Tool schema could not be evaluated") from None
        return True

    def get_definitions(self) -> list[ChatCompletionFunctionToolParam]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": deepcopy(cast(dict[str, object], validator.schema)),
                },
            }
            for tool, validator in self._tools.values()
        ]
