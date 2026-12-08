from unittest.mock import create_autospec

import pytest

from preflight.agent.models import AgentResult, AgentStatus
from preflight.agent.runner import AgentRunner
from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient, LLMError
from preflight.models import Requirement, RequirementAnalysis
from preflight.prompts import FINALIZATION_PROMPT, INVESTIGATION_PROMPT


@pytest.mark.parametrize("status", list(AgentStatus))
def test_finalizes_with_evidence_and_runner_metadata(status, analysis_payload):
    llm = create_autospec(LLMClient, instance=True)
    agent = create_autospec(AgentRunner, instance=True)
    expected = RequirementAnalysis.model_validate(analysis_payload)
    llm.generate.return_value = expected
    requirement = Requirement(description="Allow password resets.\nUse email.")
    evidence = [
        {"role": "system", "content": INVESTIGATION_PROMPT},
        {"role": "user", "content": requirement.description},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "type": "function",
                    "id": "call-1",
                    "function": {"name": "list_files", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": '["src/"]'},
    ]
    if status == AgentStatus.COMPLETED:
        evidence.append({"role": "assistant", "content": "Found src/."})
    agent.run.return_value = AgentResult(status, evidence, 2)
    original_evidence = evidence.copy()

    result = RequirementAnalyzer(llm, agent).analyze(requirement)

    agent.run.assert_called_once_with(evidence[:2])
    llm.generate.assert_called_once_with(
        [
            *original_evidence,
            {
                "role": "user",
                "content": f"Investigation status: {status.value}\n\n{FINALIZATION_PROMPT}",
            },
        ],
        RequirementAnalysis,
    )
    assert evidence == original_evidence
    assert result.analysis is expected
    assert result.investigation_status is status
    assert result.investigation_iterations == 2


def test_does_not_finalize_a_failed_investigation():
    llm = create_autospec(LLMClient, instance=True)
    agent = create_autospec(AgentRunner, instance=True)
    agent.run.side_effect = LLMError("The model response was truncated.")

    with pytest.raises(LLMError):
        RequirementAnalyzer(llm, agent).analyze(Requirement(description="Investigate."))

    llm.generate.assert_not_called()
