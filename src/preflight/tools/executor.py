import json
import math
from typing import cast

from preflight.tools.models import ToolArguments, ToolResult
from preflight.tools.registry import InvalidToolSchema, ToolRegistry


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


class ToolExecutor:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    async def execute(self, name: str, raw_arguments: str) -> ToolResult:
        tool = self.registry.get(name)
        if tool is None:
            return ToolResult.failure("UNKNOWN_TOOL", "Requested tool is not registered")

        try:
            if tool.argument_byte_limit is not None and (
                len(raw_arguments) > tool.argument_byte_limit
                or len(raw_arguments.encode("utf-8")) > tool.argument_byte_limit
            ):
                return ToolResult.failure(
                    "ARGUMENTS_TOO_LARGE", "Arguments exceeded the size limit"
                )
            decoded: object = json.loads(
                raw_arguments, parse_float=_finite_float, parse_constant=_finite_float
            )
            if not isinstance(decoded, dict):
                return ToolResult.invalid_arguments()
            arguments = cast(ToolArguments, decoded)
            if not self.registry.validate_arguments(name, arguments):
                return ToolResult.invalid_arguments()
        except (ValueError, RecursionError):
            return ToolResult.invalid_arguments()
        except InvalidToolSchema:
            return ToolResult.failure("INVALID_TOOL_SCHEMA", "Tool schema could not be evaluated")

        try:
            result = await tool.handler(arguments)
            # Normalize within the error boundary before handing data to the runner.
            payload = result.model_dump_json(warnings="error")
            return ToolResult.model_validate_json(payload)
        except FileNotFoundError:
            return ToolResult.failure("FILE_NOT_FOUND", "Requested file does not exist")
        except PermissionError:
            return ToolResult.failure("ACCESS_DENIED", "Access to the requested resource is denied")
        except TimeoutError:
            return ToolResult.failure("TIMEOUT", "Tool execution timed out", retryable=True)
        except Exception:
            return ToolResult.failure("EXECUTION_ERROR", "Tool execution failed")
