from collections.abc import Callable
from dataclasses import dataclass

from openai.types.chat import ChatCompletionFunctionToolParam
from pydantic import BaseModel

type ToolHandler = Callable[..., object]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: type[BaseModel]
    # Each input schema defines the keyword arguments for its handler.
    handler: ToolHandler

    def get_definition(self) -> ChatCompletionFunctionToolParam:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema.model_json_schema(),
            },
        }


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False


class ToolResult(BaseModel):
    success: bool
    data: object = None
    error: ToolError | None = None
