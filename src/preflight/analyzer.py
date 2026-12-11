from openai.types.chat import ChatCompletionMessageParam

from preflight.agent.runner import AgentRunner
from preflight.llm import LLMClient
from preflight.models import AnalysisResult, Requirement, RequirementAnalysis
from preflight.prompts import FINALIZATION_PROMPT, INVESTIGATION_PROMPT


class RequirementAnalyzer:
    def __init__(self, llm: LLMClient, agent: AgentRunner) -> None:
        self.llm = llm
        self.agent = agent

    async def analyze(
        self, requirement: Requirement, *, repository_context: str = ""
    ) -> AnalysisResult:
        investigation = await self.agent.run(
            [
                {"role": "system", "content": INVESTIGATION_PROMPT + repository_context},
                {"role": "user", "content": requirement.description},
            ]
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
