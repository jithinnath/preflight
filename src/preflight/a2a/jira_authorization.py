"""Resolve trusted Jira issue and project IDs using a Forge app user token."""

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, cast

import httpx2

from preflight.a2a.jira_credentials import take_jira_credentials
from preflight.jira_identity import is_jira_id

_TIMEOUT = 5.0
_MAX_RESPONSE_BYTES = 65_536
_BASE_URL = re.compile(
    r"https://(?:api\.atlassian\.com/ex/jira/|"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net/gateway/api/ex/jira/)"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/?",
    re.IGNORECASE | re.ASCII,
)


@dataclass(frozen=True, slots=True)
class AuthorizedJiraContext:
    owner_id: str
    issue_id: str
    project_id: str


class JiraAuthorizationFailure(StrEnum):
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    TRANSIENT = "transient"
    MALFORMED_RESPONSE = "malformed_response"


class JiraAuthorizationError(Exception):
    def __init__(self, failure: JiraAuthorizationFailure, *, http_status: int | None = None):
        super().__init__(failure.value)
        self.failure = failure
        self.http_status = http_status


class JiraContextAuthorizer(Protocol):
    async def authorize(self, issue_id: str) -> AuthorizedJiraContext:
        """Authorize a candidate issue ID or the issue ID from a persisted binding."""
        ...


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Jira response fields")
    return result


def _invalid_constant(_: str) -> object:
    raise ValueError("Invalid Jira JSON constant")


def _project_id(body: bytearray, issue_id: str) -> str:
    issue = _response_object(body)
    project_id = _object(_object(issue.get("fields")).get("project")).get("id")
    if issue.get("id") == issue_id and is_jira_id(project_id):
        return project_id
    raise JiraAuthorizationError(JiraAuthorizationFailure.MALFORMED_RESPONSE, http_status=200)


def _response_object(body: bytearray) -> dict[str, object]:
    try:
        return _object(
            json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        )
    except (ValueError, RecursionError):
        pass
    raise JiraAuthorizationError(JiraAuthorizationFailure.MALFORMED_RESPONSE, http_status=200)


async def _read_jira(
    url: str, user_token: bytes, *, params: Mapping[str, str] | None = None
) -> bytearray:
    body = bytearray()
    status = None
    try:
        async with (
            asyncio.timeout(_TIMEOUT),
            httpx2.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client,
            client.stream(
                "GET",
                url,
                params=params,
                headers={
                    b"Authorization": b"Bearer " + user_token,
                    b"Accept": b"application/json",
                    b"Accept-Encoding": b"identity",
                },
            ) as response,
        ):
            status = response.status_code
            if status in (401, 403, 404):
                raise JiraAuthorizationError(JiraAuthorizationFailure.DENIED, http_status=status)
            if status == 429 or 500 <= status <= 599:
                raise JiraAuthorizationError(JiraAuthorizationFailure.TRANSIENT, http_status=status)
            if (
                status != 200
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise JiraAuthorizationError(
                    JiraAuthorizationFailure.MALFORMED_RESPONSE, http_status=status
                )
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise JiraAuthorizationError(
                        JiraAuthorizationFailure.MALFORMED_RESPONSE, http_status=status
                    )
                body.extend(chunk)
    except (httpx2.HTTPError, TimeoutError):
        pass
    else:
        return body
    raise JiraAuthorizationError(JiraAuthorizationFailure.TRANSIENT, http_status=status)


class ForgeJiraContextAuthorizer:
    async def authorize(self, issue_id: str) -> AuthorizedJiraContext:
        credentials = take_jira_credentials()
        if credentials is None or not is_jira_id(issue_id):
            raise JiraAuthorizationError(JiraAuthorizationFailure.UNAVAILABLE)

        base_url = credentials.tenant_api_base_url
        if base_url is None or not _BASE_URL.fullmatch(base_url) or credentials.user_token is None:
            raise JiraAuthorizationError(JiraAuthorizationFailure.UNAVAILABLE)

        url = f"{base_url.rstrip('/')}/rest/api/3/issue/{issue_id}"
        body = await _read_jira(url, credentials.user_token, params={"fields": "project"})
        return AuthorizedJiraContext(credentials.owner_id, issue_id, _project_id(body, issue_id))

    async def authorize_administrator(self, owner_id: str, project_id: str) -> str:
        """Return the authenticated Jira account ID for this project's administrator."""
        credentials = take_jira_credentials()
        if (
            credentials is None
            or credentials.owner_id != owner_id
            or not is_jira_id(project_id)
            or credentials.tenant_api_base_url is None
            or not _BASE_URL.fullmatch(credentials.tenant_api_base_url)
            or credentials.user_token is None
            or not credentials.principal
        ):
            raise JiraAuthorizationError(JiraAuthorizationFailure.UNAVAILABLE)

        base = f"{credentials.tenant_api_base_url.rstrip('/')}/rest/api/3"
        identity = _response_object(await _read_jira(f"{base}/myself", credentials.user_token))
        account_id = identity.get("accountId")
        if account_id != credentials.principal or identity.get("active") is not True:
            raise JiraAuthorizationError(JiraAuthorizationFailure.DENIED)
        permission = "ADMINISTER_PROJECTS"
        body = await _read_jira(
            f"{base}/mypermissions",
            credentials.user_token,
            params={"projectId": project_id, "permissions": permission},
        )
        result = _object(_object(_response_object(body).get("permissions")).get(permission))
        if result.get("key") != permission or result.get("havePermission") is not True:
            raise JiraAuthorizationError(JiraAuthorizationFailure.DENIED)
        return credentials.principal
