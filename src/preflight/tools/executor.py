from pydantic import ValidationError

from preflight.tools.models import ToolError, ToolResult
from preflight.tools.registry import ToolRegistry


class ToolExecutor:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    def execute(self, name: str, raw_arguments: str) -> ToolResult:

        tool = self.registry.get(name)

        if tool is None:
            return self._failure("UNKNOWN_TOOL", "Requested tool is not registered")

        try:
            arguments = tool.input_schema.model_validate_json(raw_arguments)

        except ValidationError:
            return self._failure(
                "INVALID_ARGUMENTS",
                "Arguments must match the advertised tool schema",
            )

        try:
            result = tool.handler(**arguments.model_dump())

            # Normalize within the error boundary before handing data to the runner.
            payload = ToolResult(success=True, data=result).model_dump_json(warnings="error")
            return ToolResult.model_validate_json(payload)

        except FileNotFoundError:
            return self._failure("FILE_NOT_FOUND", "Requested file does not exist")

        except PermissionError:
            return self._failure("ACCESS_DENIED", "Access to the requested resource is denied")

        except TimeoutError:
            return self._failure("TIMEOUT", "Tool execution timed out", retryable=True)

        except Exception:
            # Unexpected handler and serialization errors must stay inside the executor.
            return self._failure("EXECUTION_ERROR", "Tool execution failed")

    @staticmethod
    def _failure(code: str, message: str, retryable: bool = False) -> ToolResult:

        return ToolResult(
            success=False,
            error=ToolError(code=code, message=message, retryable=retryable),
        )
