import asyncio
import logging
from collections.abc import Callable, Sequence
from time import monotonic

from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallUnionParam,
)

from preflight.agent.models import (
    AgentResult,
    AgentStatus,
    RepositoryEvidenceStatus,
    ToolExecutionEvent,
)
from preflight.diagnostics import elapsed_ms, event, task_trace
from preflight.llm import LLMClient, LLMError
from preflight.tools.executor import ToolExecutor
from preflight.tools.models import ToolPurpose, ToolResult
from preflight.tools.registry import ToolRegistry


class AgentRunner:
    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        executor: ToolExecutor,
        max_iterations: int = 10,
        *,
        repository_evidence_required: bool = True,
        trace: Callable[[ToolExecutionEvent], None] | None = None,
    ) -> None:
        if type(max_iterations) is not int or max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer")
        if executor.registry is not registry:
            raise ValueError("Runner and executor must use the same tool registry")

        self.llm = llm
        self.registry = registry
        self.executor = executor
        self.max_iterations = max_iterations
        self.repository_evidence_required = repository_evidence_required
        self.trace = trace

    async def _execute(self, name: str, arguments: str, iteration: int) -> ToolResult:
        tool = self.registry.get(name)
        if self.trace is None or tool is None:
            return await self.executor.execute(name, arguments)
        started = monotonic()
        outcome = "failure"
        try:
            result = await self.executor.execute(name, arguments)
            if result.success:
                outcome = "success"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self.trace(
                ToolExecutionEvent(
                    iteration, tool.name, tool.source, outcome, (monotonic() - started) * 1000
                )
            )

    async def run(self, messages: Sequence[ChatCompletionMessageParam]) -> AgentResult:
        diagnostics = task_trace.get() is not None
        if diagnostics:
            event("runner.enter", level=logging.DEBUG, max_iterations=self.max_iterations)
        transcript = list(messages)
        tools = self.registry.get_definitions()
        evidence_status = (
            RepositoryEvidenceStatus.UNAVAILABLE
            if self.repository_evidence_required
            else RepositoryEvidenceStatus.NOT_REQUIRED
        )

        for iteration in range(1, self.max_iterations + 1):
            started = monotonic()
            if diagnostics:
                event("runner.iteration_started", level=logging.DEBUG, iteration=iteration)
            message = await self.llm.complete(messages=transcript.copy(), tools=tools)
            if diagnostics:
                event(
                    "runner.model_returned",
                    level=logging.DEBUG,
                    iteration=iteration,
                    tool_calls=len(message.tool_calls or ()),
                    duration_ms=elapsed_ms(started),
                )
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
                        if evidence_status is not RepositoryEvidenceStatus.UNAVAILABLE
                        else AgentStatus.INCOMPLETE
                    ),
                    messages=transcript,
                    iterations=iteration,
                    repository_evidence_status=evidence_status,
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
                name = call.function.name
                result = await self._execute(name, call.function.arguments, iteration)
                tool = self.registry.get(name)
                if (
                    evidence_status is RepositoryEvidenceStatus.UNAVAILABLE
                    and result.success
                    and tool is not None
                    and tool.purpose is ToolPurpose.REPOSITORY_EVIDENCE
                ):
                    evidence_status = RepositoryEvidenceStatus.AVAILABLE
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
            repository_evidence_status=evidence_status,
        )
