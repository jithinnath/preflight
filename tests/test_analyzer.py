from unittest.mock import create_autospec

from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient
from preflight.models import Requirement, RequirementAnalysis
from preflight.prompts import REQUIREMENT_ANALYSIS_PROMPT


def test_analyze_sends_prompt_and_requirement(analysis_payload):
    llm = create_autospec(LLMClient, instance=True)
    expected = RequirementAnalysis.model_validate(analysis_payload)
    llm.generate.return_value = expected
    requirement = Requirement(description="Allow users to reset their passwords.\nUse email.")

    result = RequirementAnalyzer(llm).analyze(requirement)

    llm.generate.assert_called_once_with(
        [
            {"role": "system", "content": REQUIREMENT_ANALYSIS_PROMPT},
            {"role": "user", "content": requirement.description},
        ],
        RequirementAnalysis,
    )
    assert result is expected
