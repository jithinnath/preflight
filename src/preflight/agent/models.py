from dataclasses import dataclass
from enum import Enum, StrEnum

from openai.types.chat import ChatCompletionMessageParam


class AgentStatus(str, Enum):  # noqa: UP042 - Preserve the existing enum string representation.
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    MAX_ITERATIONS = "max_iterations"
    BUDGET_EXHAUSTED = "budget_exhausted"


class RepositoryEvidenceStatus(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_REQUIRED = "not_required"


@dataclass(frozen=True)
class ToolExecutionEvent:
    iteration: int
    tool_name: str
    source: str
    outcome: str
    duration_ms: float


@dataclass
class AgentResult:
    status: AgentStatus
    messages: list[ChatCompletionMessageParam]
    iterations: int
    repository_evidence_status: RepositoryEvidenceStatus
    final_response: str | None = None
