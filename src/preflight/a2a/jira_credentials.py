"""One-shot Jira credentials from an authenticated Forge request."""

import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

MAX_AUTHORIZATION_BYTES = 16_384
_USER_TOKEN = re.compile(rb"[a-zA-Z0-9._~+/-]+=*")


def _jira_user_token(headers: Sequence[tuple[bytes, bytes]]) -> bytes | None:
    values = [value for name, value in headers if name.lower() == b"x-forge-oauth-user"]
    if (
        len(values) == 1
        and len(values[0]) <= MAX_AUTHORIZATION_BYTES
        and _USER_TOKEN.fullmatch(values[0])
    ):
        return values[0]
    return None


@dataclass(frozen=True)
class JiraRequestCredentials:
    owner_id: str
    tenant_api_base_url: str | None
    user_token: bytes | None = field(repr=False)
    principal: str | None = None


@dataclass
class _CredentialHolder:
    credentials: JiraRequestCredentials | None = field(repr=False)


_request: ContextVar[_CredentialHolder | None] = ContextVar("jira_request", default=None)


@contextmanager
def jira_request(
    owner_id: str,
    tenant_api_base_url: str | None,
    headers: Sequence[tuple[bytes, bytes]],
    *,
    principal: str | None = None,
) -> Generator[None]:
    """Open a scope after FIT verification and installation authorization."""
    holder = _CredentialHolder(
        JiraRequestCredentials(owner_id, tenant_api_base_url, _jira_user_token(headers), principal)
    )
    del headers
    scope = _request.set(holder)
    try:
        yield
    finally:
        # Context copies share the holder, including when dispatch fails before consumption.
        holder.credentials = None
        _request.reset(scope)


def take_jira_credentials() -> JiraRequestCredentials | None:
    holder = _request.get()
    if holder is None:
        return None
    credentials = holder.credentials
    holder.credentials = None
    return credentials
