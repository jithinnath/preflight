from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus


class Requirement(BaseModel):
    description: str
    clarification_context: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("description")
    @classmethod
    def reject_blank_description(cls, description: str) -> str:
        if not description.strip():
            raise ValueError("Requirement description cannot be blank.")
        return description


class ClarificationQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    question: str
    blocking: bool
    rationale: str
    suggested_default: str | None

    @field_validator("question", "rationale", "suggested_default")
    @classmethod
    def reject_blank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Clarification text cannot be blank.")
        return value


class RequirementAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    assumptions: list[str]
    clarification_questions: list[ClarificationQuestion]
    implementation_steps: list[str]
    acceptance_criteria: list[str]
    edge_cases: list[str]
    test_scenarios: list[str]

    @model_validator(mode="after")
    def require_unique_question_ids(self) -> Self:
        questions = self.clarification_questions
        if len({question.id for question in questions}) != len(questions):
            raise ValueError("Clarification question IDs must be unique within an analysis.")
        return self

    @property
    def blocking_questions(self) -> tuple[ClarificationQuestion, ...]:
        return tuple(question for question in self.clarification_questions if question.blocking)


class AnalysisResult(BaseModel):
    investigation_status: AgentStatus
    investigation_iterations: int
    repository_evidence_status: RepositoryEvidenceStatus
    analysis: RequirementAnalysis


class AnalysisFailure(StrEnum):
    UNAVAILABLE = "unavailable"
    RATE_LIMIT = "rate_limit"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication"
    INVALID_REQUEST = "invalid_request"
    ANALYSIS_TIMEOUT = "analysis_timeout"
    INFERENCE_BUDGET = "inference_budget"
    ANALYSIS_BUSY = "analysis_busy"
