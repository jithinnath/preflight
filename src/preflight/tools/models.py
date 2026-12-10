from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ValidationError


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False


class ToolResult(BaseModel):
    success: bool
    data: object = None
    error: ToolError | None = None

    @classmethod
    def failure(cls, code: str, message: str, *, retryable: bool = False) -> ToolResult:
        return cls(success=False, error=ToolError(code=code, message=message, retryable=retryable))

    @classmethod
    def invalid_arguments(cls) -> ToolResult:
        return cls.failure("INVALID_ARGUMENTS", "Arguments must match the advertised tool schema")


type JSONValue = str | int | float | bool | list[JSONValue] | dict[str, JSONValue] | None
type ToolArguments = dict[str, JSONValue]
type ToolHandler = Callable[[ToolArguments], Awaitable[ToolResult]]


class ToolPurpose(StrEnum):
    GENERAL = "general"
    REPOSITORY_EVIDENCE = "repository_evidence"


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, object]
    handler: ToolHandler
    source: str = "local"
    purpose: ToolPurpose = ToolPurpose.GENERAL
    argument_byte_limit: int | None = None

    @classmethod
    def from_pydantic[Input: BaseModel](
        cls,
        name: str,
        description: str,
        input_model: type[Input],
        operation: Callable[[Input], object],
        *,
        purpose: ToolPurpose = ToolPurpose.GENERAL,
    ) -> Tool:
        async def execute(arguments: ToolArguments) -> ToolResult:
            try:
                validated = input_model.model_validate_json(json.dumps(arguments))
            except ValidationError:
                return ToolResult.invalid_arguments()
            result = await asyncio.to_thread(operation, validated)
            return ToolResult(success=True, data=result)

        return cls(name, description, input_model.model_json_schema(), execute, purpose=purpose)
