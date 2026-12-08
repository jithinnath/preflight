from openai.types.chat import ChatCompletionFunctionToolParam

from preflight.tools.models import Tool


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:

        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")

        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def get_definitions(self) -> list[ChatCompletionFunctionToolParam]:
        return [tool.get_definition() for tool in self._tools.values()]
