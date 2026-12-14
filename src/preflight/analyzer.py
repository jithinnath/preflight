import logging

from openai.types.chat import ChatCompletionMessageParam

from preflight.agent.runner import AgentRunner
from preflight.diagnostics import event, task_trace
from preflight.llm import LLMClient
from preflight.models import AnalysisResult, Requirement, RequirementAnalysis
from preflight.prompts import (
    CLARIFICATION_CONTEXT_PROMPT,
    FINALIZATION_PROMPT,
    INVESTIGATION_PROMPT,
)


class RequirementAnalyzer:
    def __init__(self, llm: LLMClient, agent: AgentRunner) -> None:
        self.llm = llm
        self.agent = agent

    async def analyze(
        self, requirement: Requirement, *, repository_context: str = ""
    ) -> AnalysisResult:
        system_prompt = INVESTIGATION_PROMPT + repository_context
        history = requirement.clarification_context
        if history is not None:
            system_prompt += CLARIFICATION_CONTEXT_PROMPT
        initial_messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": requirement.description},
        ]
        if history is not None:
            initial_messages.append(
                {"role": "user", "content": f"Clarification history (JSON):\n{history}"}
            )
        investigation = await self.agent.run(initial_messages)
        if task_trace.get() is not None:
            event(
                "runner.exit",
                level=logging.DEBUG,
                outcome=investigation.status.value,
                iterations=investigation.iterations,
                repository_evidence=investigation.repository_evidence_status.value,
            )
        messages: list[ChatCompletionMessageParam] = [
            *investigation.messages,
            {
                "role": "user",
                "content": (
                    f"Investigation status: {investigation.status.value}\n"
                    f"Repository evidence status: {investigation.repository_evidence_status.value}"
                    f"\n\n{FINALIZATION_PROMPT}"
                ),
            },
        ]
        return AnalysisResult(
            investigation_status=investigation.status,
            investigation_iterations=investigation.iterations,
            repository_evidence_status=investigation.repository_evidence_status,
            analysis=await self.llm.generate(messages, RequirementAnalysis),
        )
