import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from time import monotonic

from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallUnionParam,
    ChatCompletionToolMessageParam,
)

from preflight.agent.models import (
    AgentResult,
    AgentStatus,
    RepositoryEvidenceStatus,
    ToolExecutionEvent,
)
from preflight.diagnostics import elapsed_ms, event, task_trace
from preflight.llm import LLMClient, LLMError, LLMRequestError
from preflight.models import AnalysisFailure
from preflight.tools.executor import ToolExecutor
from preflight.tools.models import ToolPurpose, ToolResult
from preflight.tools.registry import ToolRegistry
from preflight.usage import Reservation


@dataclass(frozen=True)
class InvestigationWindow:
    started: float
    seconds: int
    finalization_seconds: float

    @property
    def deadline(self) -> float:
        return self.started + self.seconds

    @property
    def cutoff(self) -> float:
        return self.deadline - self.finalization_seconds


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
        window: InvestigationWindow | None = None,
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
        self.window = window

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

    async def run(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        *,
        reserve_finalization: Callable[[AgentResult], Reservation] | None = None,
    ) -> AgentResult:
        diagnostics = task_trace.get() is not None
        if diagnostics:
            event("runner.enter", level=logging.DEBUG, max_iterations=self.max_iterations)
        tools = self.registry.get_definitions()
        checkpoint = AgentResult(
            status=AgentStatus.BUDGET_EXHAUSTED,
            messages=list(messages),
            iterations=0,
            repository_evidence_status=(
                RepositoryEvidenceStatus.UNAVAILABLE
                if self.repository_evidence_required
                else RepositoryEvidenceStatus.NOT_REQUIRED
            ),
        )
        # Keep the latest transcript that can fund a structured request. A new
        # model turn or tool result can grow beyond the reservation for that transcript.
        reservation = reserve_finalization(checkpoint) if reserve_finalization else None
        window = self.window
        timeout = asyncio.timeout_at(window.cutoff if window else None)
        loop = asyncio.get_running_loop()
        completed_turns = 0
        try:
            async with timeout:
                for iteration in range(1, self.max_iterations + 1):
                    if window and loop.time() >= window.cutoff:
                        break
                    started = monotonic()
                    if diagnostics:
                        event("runner.iteration_started", level=logging.DEBUG, iteration=iteration)
                    message = await self.llm.complete(
                        messages=checkpoint.messages.copy(),
                        tools=tools,
                        finalization_reserve=reservation,
                    )
                    completed_turns = iteration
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
                    if not message.tool_calls:
                        if message.tool_calls is not None:
                            assistant["tool_calls"] = []
                        conclusion = replace(
                            checkpoint,
                            messages=[*checkpoint.messages, assistant],
                            iterations=iteration,
                            final_response=message.content,
                        )
                        if reserve_finalization:
                            reserve_finalization(conclusion)
                        status = (
                            AgentStatus.INCOMPLETE
                            if conclusion.repository_evidence_status
                            is RepositoryEvidenceStatus.UNAVAILABLE
                            else AgentStatus.COMPLETED
                        )
                        return replace(conclusion, status=status)

                    previous = checkpoint.messages
                    calls: list[ChatCompletionMessageToolCallUnionParam] = []
                    replies: list[ChatCompletionToolMessageParam] = []
                    for call in message.tool_calls:
                        if window and loop.time() >= window.cutoff:
                            break
                        if call.type != "function":
                            raise LLMError("The model returned invalid tool calls.")
                        name = call.function.name
                        result = await self._execute(name, call.function.arguments, iteration)
                        calls.append(
                            {
                                "type": "function",
                                "id": call.id,
                                "function": {"name": name, "arguments": call.function.arguments},
                            }
                        )
                        replies.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.id,
                                "content": result.model_dump_json(),
                            }
                        )
                        evidence_status = checkpoint.repository_evidence_status
                        tool = self.registry.get(name)
                        if (
                            evidence_status is RepositoryEvidenceStatus.UNAVAILABLE
                            and result.success
                            and tool is not None
                            and tool.purpose is ToolPurpose.REPOSITORY_EVIDENCE
                        ):
                            evidence_status = RepositoryEvidenceStatus.AVAILABLE
                        candidate = AgentResult(
                            status=AgentStatus.BUDGET_EXHAUSTED,
                            messages=[
                                *previous,
                                {**assistant, "tool_calls": calls.copy()},
                                *replies,
                            ],
                            iterations=iteration,
                            repository_evidence_status=evidence_status,
                        )
                        if reserve_finalization:
                            reservation = reserve_finalization(candidate)
                        checkpoint = candidate
                    if window and loop.time() >= window.cutoff:
                        break
                else:
                    return replace(checkpoint, status=AgentStatus.MAX_ITERATIONS)
        except LLMRequestError as exc:
            if reserve_finalization is None or exc.category is not AnalysisFailure.INFERENCE_BUDGET:
                raise
            return replace(checkpoint, iterations=completed_turns)
        except TimeoutError:
            if not timeout.expired():
                raise
        if window is not None:
            event(
                "llm.budget_exhausted",
                level=logging.WARNING,
                dimension="time_seconds",
                phase="investigation",
                operation="finalization_window",
                consumed=round(loop.time() - window.started, 3),
                requested_reservation=window.finalization_seconds,
                limit=window.seconds,
            )
        return replace(checkpoint, iterations=completed_turns)
