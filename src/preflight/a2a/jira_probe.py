"""Opt-in live verification of the Forge Jira authorization adapter."""

from a2a.types import Message

from preflight.a2a.jira_authorization import JiraAuthorizationError, JiraContextAuthorizer
from preflight.a2a.jira_input import jira_assignment_issue_id
from preflight.diagnostics import event


async def probe_assignment(message: Message | None, authorizer: JiraContextAuthorizer) -> None:
    issue_id = jira_assignment_issue_id(message)
    if issue_id is None:
        return
    try:
        await authorizer.authorize(issue_id)
    except JiraAuthorizationError as exc:
        event("jira.authorization_probe", outcome=exc.failure.value, http_status=exc.http_status)
    else:
        event("jira.authorization_probe", outcome="confirmed", http_status=200)
