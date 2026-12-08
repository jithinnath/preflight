from collections.abc import Sequence

from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallUnionParam,
)

from preflight.agent.models import AgentResult, AgentStatus
from preflight.llm import LLMClient, LLMError
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry


class AgentRunner:
    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        executor: ToolExecutor,
        max_iterations: int = 10,
    ) -> None:
        if type(max_iterations) is not int or max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer")
        if executor.registry is not registry:
            raise ValueError("Runner and executor must use the same tool registry")

        self.llm = llm
        self.registry = registry
        self.executor = executor
        self.max_iterations = max_iterations

    def run(self, messages: Sequence[ChatCompletionMessageParam]) -> AgentResult:
        transcript = list(messages)
        tools = self.registry.get_definitions()
        has_successful_tool_result = False

        for iteration in range(1, self.max_iterations + 1):
            message = self.llm.complete(messages=transcript.copy(), tools=tools)
            assistant: ChatCompletionAssistantMessageParam = {"role": "assistant"}
            if message.content is not None:
                assistant["content"] = message.content
            transcript.append(assistant)

            if not message.tool_calls:
                if message.tool_calls is not None:
                    assistant["tool_calls"] = []
                return AgentResult(
                    status=(
                        AgentStatus.COMPLETED
                        if has_successful_tool_result or not tools
                        else AgentStatus.INCOMPLETE
                    ),
                    messages=transcript,
                    iterations=iteration,
                    final_response=message.content,
                )

            calls: list[ChatCompletionMessageToolCallUnionParam] = []
            assistant["tool_calls"] = calls
            for call in message.tool_calls:
                if call.type != "function":
                    raise LLMError("The model returned invalid tool calls.")
                calls.append(
                    {
                        "type": "function",
                        "id": call.id,
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        },
                    }
                )
                result = self.executor.execute(call.function.name, call.function.arguments)
                has_successful_tool_result |= result.success
                transcript.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": result.model_dump_json(),
                    }
                )

        return AgentResult(
            status=AgentStatus.MAX_ITERATIONS,
            messages=transcript,
            iterations=self.max_iterations,
        )
