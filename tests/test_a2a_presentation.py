import pytest

from preflight.a2a.presentation import render_analysis_markdown
from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.models import AnalysisResult, ClarificationQuestion, RequirementAnalysis


@pytest.fixture
def result(analysis_payload):
    return AnalysisResult(
        investigation_status=AgentStatus.COMPLETED,
        investigation_iterations=2,
        repository_evidence_status=RepositoryEvidenceStatus.AVAILABLE,
        analysis=RequirementAnalysis.model_validate(analysis_payload),
    )


def test_markdown_renders_all_sections_deterministically(result):
    assert render_analysis_markdown(result) == (
        "# Requirement analysis\n\n"
        "## Summary\n\nAllow users to reset their passwords\\.\n\n"
        "## Assumptions\n\n- Users have a verified email address\\.\n\n"
        "## Clarification questions\n\n"
        "- **Blocking** (reset\\-link\\-expiry). When should reset links expire? "
        "**Rationale**. An existing security policy may require a specific expiry\\.\n\n"
        "## Implementation steps\n\n- Send a time\\-limited reset link\\.\n\n"
        "## Acceptance criteria\n\n- A valid link allows one password reset\\.\n\n"
        "## Edge cases\n\n- A link has already been redeemed\\.\n\n"
        "## Test scenarios\n\n- Redeem a valid reset link\\.\n"
    )


@pytest.mark.parametrize(
    ("status", "evidence", "notice"),
    [
        (
            AgentStatus.INCOMPLETE,
            RepositoryEvidenceStatus.UNAVAILABLE,
            "**Provisional analysis.** The repository investigation was incomplete.\n\n"
            "Repository evidence was unavailable.\n\n",
        ),
        (
            AgentStatus.MAX_ITERATIONS,
            RepositoryEvidenceStatus.AVAILABLE,
            "**Provisional analysis.** "
            "The repository investigation reached its iteration limit.\n\n",
        ),
        (
            AgentStatus.COMPLETED,
            RepositoryEvidenceStatus.NOT_REQUIRED,
            "Repository evidence was not required.\n\n",
        ),
    ],
)
def test_markdown_reports_investigation_and_evidence_limits(result, status, evidence, notice):
    result.investigation_status = status
    result.repository_evidence_status = evidence
    assert render_analysis_markdown(result).startswith(
        f"# Requirement analysis\n\n{notice}## Summary"
    )


def test_markdown_keeps_generated_markup_literal(result):
    result.analysis.summary = (
        "<script>alert(1)</script>\n\n# Heading\r\n"
        "[Open](javascript:alert(1)) ![Tracker](https://evil.invalid/image) "
        "<https://evil.invalid> www.evil.invalid user@evil.invalid ``https://evil.invalid` "
        "&lt;iframe&gt;"
    )
    result.analysis.assumptions = ["Add a new line\n- injected list", "\n\t"]
    result.analysis.clarification_questions = []

    markdown = render_analysis_markdown(result)

    assert markdown.splitlines()[4] == (
        r"\<script\>alert\(1\)\</script\> \# Heading "
        "` [Open](javascript:alert(1)) ` ` ![Tracker](https://evil.invalid/image) ` "
        "` <https://evil.invalid> ` ` www.evil.invalid ` ` user@evil.invalid ` "
        r"``` ``https://evil.invalid` ``` \&lt;iframe\&gt;"
    )
    assert "## Assumptions\n\n- Add a new line \\- injected list\n\n" in markdown
    assert "## Clarification questions\n\nNone provided.\n\n" in markdown


def test_markdown_renders_non_blocking_question_and_escapes_all_generated_fields(result):
    result.analysis.clarification_questions.append(
        ClarificationQuestion(
            id="email_subject",
            question="Use <subject>?",
            blocking=False,
            rationale="See [example](https://example.invalid).",
            suggested_default="Reset your password\n- injected item",
        )
    )

    markdown = render_analysis_markdown(result)
    assert (
        r"- **Non-blocking** (email\_subject). Use \<subject\>? "
        "**Rationale**. See ` [example](https://example.invalid). ` "
        r"**Suggested default**. Reset your password \- injected item"
    ) in markdown
