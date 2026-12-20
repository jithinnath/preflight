import asyncio
from contextvars import copy_context
from dataclasses import FrozenInstanceError, asdict
from functools import partial

import httpx2
import pytest

from preflight.a2a import jira_authorization
from preflight.a2a.jira_authorization import (
    AuthorizedJiraContext,
    ForgeJiraContextAuthorizer,
    JiraAuthorizationError,
    JiraAuthorizationFailure,
)
from preflight.a2a.jira_credentials import jira_request, take_jira_credentials

BASE_URL = "https://api.atlassian.com/ex/jira/12345678-1234-1234-1234-123456789abc"


def token_headers(token: bytes) -> list[tuple[bytes, bytes]]:
    return [(b"X-Forge-OAuth-User", token)]


def install_transport(monkeypatch, handler):
    monkeypatch.setattr(
        httpx2, "AsyncClient", partial(httpx2.AsyncClient, transport=httpx2.MockTransport(handler))
    )


def issue_response(issue_id: str, project_id: str) -> httpx2.Response:
    return httpx2.Response(
        200,
        stream=httpx2.ByteStream(
            f'{{"id":"{issue_id}","fields":{{"project":{{"id":"{project_id}"}}}}}}'.encode()
        ),
    )


@pytest.mark.anyio
async def test_authorize_explicit_issue_is_one_shot_and_returns_only_identity(monkeypatch):
    async def respond(request):
        assert take_jira_credentials() is None
        assert str(request.url) == f"{BASE_URL}/rest/api/3/issue/13?fields=project"
        assert request.headers["authorization"] == "Bearer fixture-token"
        return issue_response("13", "27")

    install_transport(monkeypatch, respond)
    authorizer = ForgeJiraContextAuthorizer()
    with jira_request("verified-owner", BASE_URL, token_headers(b"fixture-token")):
        copied = copy_context()
        result = await authorizer.authorize("13")
        assert copied.run(take_jira_credentials) is None
        with pytest.raises(JiraAuthorizationError) as error:
            await authorizer.authorize("13")
    assert error.value.failure is JiraAuthorizationFailure.UNAVAILABLE
    assert result == AuthorizedJiraContext("verified-owner", "13", "27")
    assert asdict(result) == {"owner_id": "verified-owner", "issue_id": "13", "project_id": "27"}
    with pytest.raises(FrozenInstanceError):
        result.issue_id = "42"  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.anyio
async def test_concurrent_requests_authorize_their_own_issue(monkeypatch):
    received = {}
    both_arrived = asyncio.Event()

    async def respond(request):
        issue_id = request.url.path.rsplit("/", 1)[1]
        received[issue_id] = request.headers["authorization"]
        if len(received) == 2:
            both_arrived.set()
        await both_arrived.wait()
        return issue_response(issue_id, issue_id + "0")

    install_transport(monkeypatch, respond)
    authorizer = ForgeJiraContextAuthorizer()

    async def authorize(issue_id: str):
        with jira_request(
            f"owner-{issue_id}", BASE_URL, token_headers(f"token-{issue_id}".encode())
        ):
            return await authorizer.authorize(issue_id)

    first, second = await asyncio.gather(authorize("13"), authorize("27"))
    assert first == AuthorizedJiraContext("owner-13", "13", "130")
    assert second == AuthorizedJiraContext("owner-27", "27", "270")
    assert received == {"13": "Bearer token-13", "27": "Bearer token-27"}


@pytest.mark.parametrize("token", [b"", b"bad token", b"foo,bar", b"token\r\n", b"x" * 16_385])
@pytest.mark.anyio
async def test_malformed_credentials_unavailable(token):
    with (
        jira_request("owner", BASE_URL, token_headers(token)),
        pytest.raises(JiraAuthorizationError) as error,
    ):
        await ForgeJiraContextAuthorizer().authorize("13")
    assert error.value.failure is JiraAuthorizationFailure.UNAVAILABLE


@pytest.mark.parametrize(
    "body",
    [
        b'{"id":"13","id":"13","fields":{"project":{"id":"27"}}}',
        b'{"id":"13","fields":{"project":{"id":"27","id":"28"}}}',
        b'{"id":13,"fields":{"project":{"id":"27"}}}',
        b'{"id":"13","fields":{"project":{"id":"027"}}}',
        b'{"id":"13","fields":{"project":{"id":27}}}',
        b'{"id":"13","fields":{"project":{"id":"27"}},"extra":NaN}',
        b'["13","27"]',
    ],
)
@pytest.mark.anyio
async def test_rejects_malformed_and_ambiguous_jira_response(monkeypatch, body):
    install_transport(monkeypatch, lambda _: httpx2.Response(200, stream=httpx2.ByteStream(body)))
    with (
        jira_request("owner", BASE_URL, token_headers(b"fixture-token")),
        pytest.raises(JiraAuthorizationError) as error,
    ):
        await ForgeJiraContextAuthorizer().authorize("13")
    assert error.value.failure is JiraAuthorizationFailure.MALFORMED_RESPONSE
    assert error.value.http_status == 200
    assert error.value.__context__ is None


@pytest.mark.anyio
async def test_deadline_and_sanitized_error(monkeypatch):
    async def respond(_):
        await asyncio.Future()

    install_transport(monkeypatch, respond)
    monkeypatch.setattr(jira_authorization, "_TIMEOUT", 0.01)
    with jira_request("owner", BASE_URL, token_headers(b"fixture-token")):
        with pytest.raises(JiraAuthorizationError) as error:
            await ForgeJiraContextAuthorizer().authorize("13")
        assert take_jira_credentials() is None
    assert error.value.failure is JiraAuthorizationFailure.TRANSIENT
    assert error.value.http_status is None
    assert error.value.__context__ is None


def test_exception_clears_unused_credentials_in_copied_context():
    contexts = []
    with (
        pytest.raises(RuntimeError, match="dispatch failed"),
        jira_request("owner", BASE_URL, token_headers(b"fixture-token")),
    ):
        contexts.append(copy_context())
        raise RuntimeError("dispatch failed")
    assert take_jira_credentials() is None
    assert contexts[0].run(take_jira_credentials) is None


@pytest.mark.parametrize("during_authorization", [False, True])
@pytest.mark.anyio
async def test_cancelled_request_clears_copied_context(monkeypatch, during_authorization):
    waiting = asyncio.Event()
    contexts = []

    async def suspend():
        waiting.set()
        await asyncio.Future()

    async def respond(_):
        assert take_jira_credentials() is None
        await suspend()
        pytest.fail("Jira call should have been cancelled")

    install_transport(monkeypatch, respond)

    async def request():
        with jira_request("owner", BASE_URL, token_headers(b"fixture-token")):
            contexts.append(copy_context())
            if during_authorization:
                await ForgeJiraContextAuthorizer().authorize("13")
            else:
                await suspend()

    task = asyncio.create_task(request())
    async with asyncio.timeout(1):
        await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert contexts[0].run(take_jira_credentials) is None
