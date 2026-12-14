from dataclasses import dataclass
from enum import StrEnum

from preflight.models import RequirementAnalysis


class ClarificationDecision(StrEnum):
    COMPLETE = "complete"
    REQUEST_ANSWERS = "request_answers"
    ROUND_LIMIT_REACHED = "round_limit_reached"


@dataclass(frozen=True)
class ClarificationPolicy:
    max_rounds: int = 2

    def __post_init__(self) -> None:
        if type(self.max_rounds) is not int or not 0 <= self.max_rounds <= 2:
            raise ValueError("The clarification round limit must be an integer from zero to two.")

    def decide(self, analysis: RequirementAnalysis, *, rounds_used: int) -> ClarificationDecision:
        if rounds_used < 0:
            raise ValueError("Clarification rounds used cannot be negative.")
        if not analysis.blocking_questions:
            return ClarificationDecision.COMPLETE
        if rounds_used >= self.max_rounds:
            return ClarificationDecision.ROUND_LIMIT_REACHED
        return ClarificationDecision.REQUEST_ANSWERS
