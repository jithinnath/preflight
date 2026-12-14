import re

from preflight.workflow.models import ClarificationAnswer, ClarificationRound, SubmitAnswers

_LABEL = re.compile(
    r"^(?:[-*]\s+)?(?:([0-9]+)(?:\s*:(?![0-9])\s*|[.)](?:\s+|$))|"
    r"`?([a-z][a-z0-9_-]{0,63})`?\s*:\s*)(.*)$"
)


def parse_answers(text: str, pending: ClarificationRound) -> SubmitAnswers | None:
    """Read one plain answer or one explicitly labelled answer per question."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None

    question_ids = tuple(question.id for question in pending.questions)
    labels = {str(index): question_id for index, question_id in enumerate(question_ids, 1)}
    labels.update({question_id: question_id for question_id in question_ids})
    matches = [_LABEL.fullmatch(line) for line in lines]
    if len(question_ids) == 1 and not any(matches):
        return SubmitAnswers(pending.number, (ClarificationAnswer(question_ids[0], text.strip()),))

    answers: dict[str, ClarificationAnswer] = {}
    for match in matches:
        if match is None:
            return None
        number, question_label, answer = match.groups()
        question_id = labels.get(number or question_label)
        if question_id is None or question_id in answers or not answer.strip():
            return None
        answers[question_id] = ClarificationAnswer(question_id, answer.strip())
    if answers.keys() != set(question_ids):
        return None
    return SubmitAnswers(
        pending.number, tuple(answers[question_id] for question_id in question_ids)
    )
