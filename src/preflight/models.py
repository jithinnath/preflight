from pydantic import BaseModel, ConfigDict, field_validator

from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus


class Requirement(BaseModel):
    description: str

    @field_validator("description")
    @classmethod
    def reject_blank_description(cls, description: str) -> str:
        if not description.strip():
            raise ValueError("Requirement description cannot be blank.")
        return description


class RequirementAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    assumptions: list[str]
    clarification_questions: list[str]
    implementation_steps: list[str]
    acceptance_criteria: list[str]
    edge_cases: list[str]
    test_scenarios: list[str]


class AnalysisResult(BaseModel):
    investigation_status: AgentStatus
    investigation_iterations: int
    repository_evidence_status: RepositoryEvidenceStatus
    analysis: RequirementAnalysis
