import re
from enum import StrEnum

from a2a.helpers.proto_helpers import new_data_part, new_text_part
from a2a.types import Part

from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.models import AnalysisFailure, AnalysisResult, ClarificationQuestion
from preflight.workflow.models import Workflow

JSON_OUTPUT_MODE = "application/json"
MARKDOWN_OUTPUT_MODE = "text/markdown"
ANALYSIS_ARTIFACT_NAME = "requirement-analysis"
ANALYSIS_FAILED_TEXT = "Requirement analysis failed."
_FAILURE_GUIDANCE = {
    AnalysisFailure.UNAVAILABLE: (
        "The model is temporarily unavailable. Try a new assignment later."
    ),
    AnalysisFailure.RATE_LIMIT: "The model is rate limited. Wait before trying a new assignment.",
    AnalysisFailure.QUOTA: "Ask the PreFlight operator to check the model quota or gateway budget.",
    AnalysisFailure.TIMEOUT: "The model did not respond in time. Try a new assignment later.",
    AnalysisFailure.AUTHENTICATION: "Ask the PreFlight operator to check the model credentials.",
    AnalysisFailure.INVALID_REQUEST: "Ask the PreFlight operator to check the model configuration.",
    AnalysisFailure.ANALYSIS_TIMEOUT: (
        "Analysis reached its time limit. Try a new assignment with a narrower scope."
    ),
    AnalysisFailure.INFERENCE_BUDGET: (
        "Analysis reached its inference budget before completion. "
        "Try a new assignment with a narrower scope."
    ),
    AnalysisFailure.ANALYSIS_BUSY: (
        "PreFlight is at capacity. Wait before trying a new assignment."
    ),
}


class OutputProfile(StrEnum):
    STANDARD = "standard"
    JIRA = "jira"

    @property
    def publishes_json_artifact(self) -> bool:
        return self is OutputProfile.STANDARD

    @property
    def output_modes(self) -> list[str]:
        if self.publishes_json_artifact:
            return [JSON_OUTPUT_MODE, MARKDOWN_OUTPUT_MODE]
        return [MARKDOWN_OUTPUT_MODE]


def analysis_failure_part(workflow: Workflow) -> Part:
    category = workflow.failure_category
    guidance = _FAILURE_GUIDANCE[category] if category is not None else None
    return Part(text=f"{ANALYSIS_FAILED_TEXT} {guidance}" if guidance else ANALYSIS_FAILED_TEXT)


def clarification_part(workflow: Workflow, *, retry: bool = False) -> Part:
    pending = workflow.rounds[-1]
    return new_text_part(
        render_clarification_markdown(pending.questions, pending.number, retry=retry),
        MARKDOWN_OUTPUT_MODE,
    )


def completion_part(workflow: Workflow) -> Part:
    return new_text_part(
        render_analysis_markdown(
            _final_result(workflow), round_limit_reached=workflow.round_limit_reached
        ),
        MARKDOWN_OUTPUT_MODE,
    )


def analysis_artifact(workflow: Workflow) -> tuple[list[Part], dict[str, bool]]:
    metadata = {"provisional": workflow.provisional}
    if workflow.round_limit_reached:
        metadata["round_limit_reached"] = True
    return [
        new_data_part(_final_result(workflow).model_dump(mode="json"), JSON_OUTPUT_MODE)
    ], metadata


def _final_result(workflow: Workflow) -> AnalysisResult:
    if workflow.final_result is None:
        raise ValueError("The completed workflow has no final result.")
    return workflow.final_result


_MARKDOWN_ESCAPES = str.maketrans({char: f"\\{char}" for char in r"\`*_{}[]<>()#+-.!|~&=$"})
_LINK_LIKE = re.compile(r":\S|@|[.\u3002\uff0e\uff61]\S")
_BACKTICKS = re.compile(r"`+")

_INVESTIGATION_LIMITS = {
    AgentStatus.INCOMPLETE: "The repository investigation was incomplete.",
    AgentStatus.BUDGET_EXHAUSTED: "The repository investigation reached its budget.",
    AgentStatus.MAX_ITERATIONS: "The repository investigation reached its iteration limit.",
}
_EVIDENCE_LIMITS = {
    RepositoryEvidenceStatus.UNAVAILABLE: "Repository evidence was unavailable.",
    RepositoryEvidenceStatus.NOT_REQUIRED: "Repository evidence was not required.",
}


def _literal_word(word: str) -> str:
    if _LINK_LIKE.search(word):
        # A code span also suppresses bare URL and email autolinks in Markdown extensions.
        longest_run = max(map(len, _BACKTICKS.findall(word)), default=0)
        fence = "`" * (longest_run + 1)
        return f"{fence} {word} {fence}"
    return word.translate(_MARKDOWN_ESCAPES)


def _literal_text(value: str) -> str:
    # Whitespace normalization keeps generated input within its paragraph or list item.
    return " ".join(_literal_word(word) for word in value.split())


def _clarification_bullet(question: ClarificationQuestion) -> str:
    classification = "Blocking" if question.blocking else "Non-blocking"
    details = (
        f"- **{classification}** ({_literal_text(question.id)}). "
        f"{_literal_text(question.question)} **Rationale**. {_literal_text(question.rationale)}"
    )
    if question.suggested_default is not None:
        details += f" **Suggested default**. {_literal_text(question.suggested_default)}"
    return details


def _text_bullets(items: list[str]) -> list[str]:
    return [f"- {_literal_text(item)}" for item in items if item.strip()]


def render_clarification_markdown(
    questions: tuple[ClarificationQuestion, ...], round_number: int, *, retry: bool
) -> str:
    blocks = [f"## Clarification needed (round {round_number})"]
    if retry:
        blocks.append("The reply could not be matched to all of the questions below.")
    blocks.append(
        "Reply in plain text."
        if len(questions) == 1
        else "Reply with one answer per line, using the question number or ID followed by a colon."
    )
    blocks.append(
        "\n".join(
            f"{index}. **`{question.id}`**. {_literal_text(question.question)}"
            for index, question in enumerate(questions, 1)
        )
    )
    return "\n\n".join(blocks) + "\n"


def render_analysis_markdown(result: AnalysisResult, *, round_limit_reached: bool = False) -> str:
    """Render structured analysis as Markdown with generated content treated as literal text."""
    analysis = result.analysis
    blocks = ["# Requirement analysis"]
    questions = analysis.clarification_questions
    if round_limit_reached:
        blocks.extend(
            [
                "**Provisional analysis.** The clarification round limit was reached.",
                "## Unresolved blockers",
                "\n".join(_clarification_bullet(q) for q in analysis.blocking_questions),
            ]
        )
        questions = [question for question in questions if not question.blocking]
    if limit := _INVESTIGATION_LIMITS.get(result.investigation_status):
        blocks.append(f"**Provisional analysis.** {limit}")
    if limit := _EVIDENCE_LIMITS.get(result.repository_evidence_status):
        blocks.append(limit)

    summary = _literal_text(analysis.summary)
    blocks.extend(["## Summary", summary or "None provided."])
    for heading, bullets in (
        ("Assumptions", _text_bullets(analysis.assumptions)),
        (
            "Clarification questions",
            [_clarification_bullet(q) for q in questions],
        ),
        ("Implementation steps", _text_bullets(analysis.implementation_steps)),
        ("Acceptance criteria", _text_bullets(analysis.acceptance_criteria)),
        ("Edge cases", _text_bullets(analysis.edge_cases)),
        ("Test scenarios", _text_bullets(analysis.test_scenarios)),
    ):
        blocks.extend([f"## {heading}", "\n".join(bullets) or "None provided."])
    return "\n\n".join(blocks) + "\n"
