from preflight.llm import LLMClient
from preflight.models import Requirement, RequirementAnalysis
from preflight.prompts import REQUIREMENT_ANALYSIS_PROMPT


class RequirementAnalyzer:

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def analyze(
        self, requirement: Requirement
    ) -> RequirementAnalysis:

        messages = [
            {
                "role": "system",
                "content": REQUIREMENT_ANALYSIS_PROMPT
            },
            {
                "role": "user",
                "content": requirement.description
            }
        ]

        return self.llm.generate(
            messages,
            RequirementAnalysis
        )
