from dataclasses import dataclass
from enum import Enum

from openai.types.chat import ChatCompletionMessageParam


class AgentStatus(str, Enum):  # noqa: UP042 - Preserve the existing enum string representation.
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    MAX_ITERATIONS = "max_iterations"


@dataclass
class AgentResult:
    status: AgentStatus
    messages: list[ChatCompletionMessageParam]
    iterations: int
    final_response: str | None = None
