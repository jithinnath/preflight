import json
from dataclasses import dataclass, replace
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, field_validator

from preflight.agent.models import AgentStatus
from preflight.jira_identity import is_jira_id
from preflight.models import AnalysisFailure, AnalysisResult, ClarificationQuestion, Requirement
from preflight.repository_config.models import RepositoryBinding
from preflight.workflow.policy import ClarificationDecision, ClarificationPolicy


class WorkflowState(StrEnum):
    READY = "ready"
    RUNNING = "running"
    AWAITING_ANSWERS = "awaiting_answers"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class InvalidWorkflowTransition(ValueError):
    """The requested event cannot be applied in the current state."""


@dataclass(frozen=True)
class ClarificationAnswer:
    question_id: str
    text: str

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Clarification answers cannot be blank.")


@dataclass(frozen=True)
class ClarificationRound:
    number: int
    analysis: AnalysisResult
    answers: tuple[ClarificationAnswer, ...] = ()

    @property
    def questions(self) -> tuple[ClarificationQuestion, ...]:
        return self.analysis.analysis.blocking_questions


@dataclass(frozen=True)
class StartAnalysis:
    """Claim a ready workflow for an independent analysis run."""


@dataclass(frozen=True)
class AnalysisFinished:
    result: AnalysisResult


@dataclass(frozen=True)
class SubmitAnswers:
    round_number: int
    answers: tuple[ClarificationAnswer, ...]


@dataclass(frozen=True)
class ResumeAnalysis:
    """Accept the answers and claim execution in the same transition."""

    submission: SubmitAnswers


@dataclass(frozen=True)
class AnalysisFailed:
    """End the workflow when the analysis run fails."""

    category: AnalysisFailure | None = None


@dataclass(frozen=True)
class AnalysisInterrupted:
    """Fail a ready or running workflow whose process stopped."""


@dataclass(frozen=True)
class AnalysisCancelled:
    """End a running workflow or one waiting for answers."""


type WorkflowEvent = (
    StartAnalysis
    | AnalysisFinished
    | SubmitAnswers
    | ResumeAnalysis
    | AnalysisFailed
    | AnalysisInterrupted
    | AnalysisCancelled
)


class ManagedRepositoryContext(BaseModel):
    """Jira issue and repository identity fixed at workflow creation."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    jira_issue_id: str
    repository: RepositoryBinding

    @field_validator("jira_issue_id", mode="before")
    @classmethod
    def validate_issue_id(cls, value: object) -> str:
        if not is_jira_id(value):
            raise ValueError("Invalid Jira issue ID.")
        return value


@dataclass(frozen=True)
class Workflow:
    id: UUID
    owner_id: str
    original_requirement: str
    policy: ClarificationPolicy
    version: int = 0
    state: WorkflowState = WorkflowState.READY
    rounds: tuple[ClarificationRound, ...] = ()
    final_result: AnalysisResult | None = None
    round_limit_reached: bool = False
    managed_context: ManagedRepositoryContext | None = None
    failure_category: AnalysisFailure | None = None

    def __post_init__(self) -> None:
        if (
            self.managed_context is not None
            and self.managed_context.repository.owner_id != self.owner_id
        ):
            raise ValueError("The managed repository owner must match the workflow owner.")

    @classmethod
    def create(
        cls,
        owner_id: str,
        description: str,
        *,
        policy: ClarificationPolicy,
        managed_context: ManagedRepositoryContext | None = None,
    ) -> "Workflow":
        if not owner_id.strip():
            raise ValueError("Workflow owner ID cannot be blank.")
        requirement = Requirement(description=description)
        return cls(
            uuid4(), owner_id, requirement.description, policy, managed_context=managed_context
        )

    def apply(self, event: WorkflowEvent) -> "Workflow":
        match self.state, event:
            case WorkflowState.READY, StartAnalysis():
                updated = replace(self, state=WorkflowState.RUNNING)
            case WorkflowState.RUNNING, AnalysisFinished(result=result):
                updated = self._finish_analysis(result)
            case WorkflowState.RUNNING, AnalysisFailed(category=category):
                updated = replace(self, state=WorkflowState.FAILED, failure_category=category)
            case WorkflowState.READY | WorkflowState.RUNNING, AnalysisInterrupted():
                updated = replace(self, state=WorkflowState.FAILED)
            case WorkflowState.RUNNING | WorkflowState.AWAITING_ANSWERS, AnalysisCancelled():
                updated = replace(self, state=WorkflowState.CANCELLED)
            case WorkflowState.AWAITING_ANSWERS, SubmitAnswers() as submission:
                updated = self._submit_answers(submission)
            case WorkflowState.AWAITING_ANSWERS, ResumeAnalysis(submission=submission):
                updated = replace(self._submit_answers(submission), state=WorkflowState.RUNNING)
            case _:
                raise InvalidWorkflowTransition(
                    f"Cannot apply {type(event).__name__} in {self.state}."
                )
        return replace(updated, version=self.version + 1)

    @property
    def provisional(self) -> bool:
        return self.final_result is not None and (
            self.round_limit_reached
            or self.final_result.investigation_status != AgentStatus.COMPLETED
        )

    @property
    def unresolved_blockers(self) -> tuple[ClarificationQuestion, ...]:
        """Return blockers carried forward in the terminal analysis."""
        return self.final_result.analysis.blocking_questions if self.final_result else ()

    def _finish_analysis(self, result: AnalysisResult) -> "Workflow":
        decision = self.policy.decide(result.analysis, rounds_used=len(self.rounds))
        if decision is ClarificationDecision.REQUEST_ANSWERS:
            clarification = ClarificationRound(number=len(self.rounds) + 1, analysis=result)
            return replace(
                self, state=WorkflowState.AWAITING_ANSWERS, rounds=(*self.rounds, clarification)
            )
        return replace(
            self,
            state=WorkflowState.COMPLETED,
            final_result=result,
            round_limit_reached=decision is ClarificationDecision.ROUND_LIMIT_REACHED,
        )

    def _submit_answers(self, submission: SubmitAnswers) -> "Workflow":
        pending = self.rounds[-1]
        if submission.round_number != pending.number:
            raise InvalidWorkflowTransition(
                "The submitted clarification round is no longer active."
            )
        answers = {answer.question_id: answer for answer in submission.answers}
        question_ids = tuple(question.id for question in pending.questions)
        if len(answers) != len(submission.answers) or answers.keys() != set(question_ids):
            raise InvalidWorkflowTransition("Submit exactly one answer per blocking question.")
        answered = replace(
            pending, answers=tuple(answers[question_id] for question_id in question_ids)
        )
        return replace(self, state=WorkflowState.READY, rounds=(*self.rounds[:-1], answered))

    def requirement_for_run(self) -> Requirement:
        """Build input for a fresh analysis after the workflow has been claimed."""
        if self.state is not WorkflowState.RUNNING:
            raise InvalidWorkflowTransition(
                "The workflow must be running to prepare analysis input."
            )
        if not self.rounds:
            return Requirement(description=self.original_requirement)

        history = [
            {
                "round": clarification.number,
                "previous_analysis": clarification.analysis.model_dump(mode="json"),
                "user_answers": {
                    answer.question_id: answer.text for answer in clarification.answers
                },
            }
            for clarification in self.rounds
        ]
        return Requirement(
            description=self.original_requirement,
            clarification_context=json.dumps(history, ensure_ascii=False),
        )
