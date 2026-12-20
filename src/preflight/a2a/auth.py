import asyncio
import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from ipaddress import ip_address
from time import monotonic
from typing import Any, cast

import httpx2
import jwt
from a2a.server.context import ServerCallContext
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.utils.errors import InternalError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from preflight.a2a.jira_credentials import MAX_AUTHORIZATION_BYTES, jira_request
from preflight.diagnostics import event
from preflight.jira_identity import is_jira_id

# Forge Remote essentials specifies the endpoint and issuer. Its commercial JWKS
# advertises RSA signing keys with alg=RS256.
FORGE_JWKS_URL = "https://forge.cdn.prod.atlassian-dev.net/.well-known/jwks.json"
FORGE_ISSUER = "forge/invocation-token"
FORGE_ALGORITHM = "RS256"
JWKS_TIMEOUT = 5.0
JWKS_TTL = 300.0
JWKS_RETRY_INTERVAL = 10.0
MAX_JWKS_BYTES = 65_536

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_APP_ID = re.compile(rf"ari:cloud:ecosystem::app/{_UUID}")
_INSTALLATION_ID = re.compile(rf"ari:cloud:ecosystem::installation/{_UUID}")
_BEARER = re.compile(rb"Bearer +([a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+)", re.I)
_AUTHENTICATED_OWNER = "preflight.authenticated_owner"
_FIT_EXPIRY = "preflight.fit_expiry"
_SETTINGS_PROJECT = "preflight.settings_project"
_SETTINGS_MODULE = "preflight-repository-settings"
_SETTINGS_ENDPOINT = "preflight-settings-endpoint"
SETTINGS_PREFIX = "/forge/repository"


def is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ForgeAuthConfig:
    app_id: str
    installation_ids: frozenset[str] = frozenset()
    environment_type: str | None = None

    def __post_init__(self) -> None:
        if not _APP_ID.fullmatch(self.app_id):
            raise ValueError("FORGE_APP_ID must be a full Forge app ARI")
        if any(not _INSTALLATION_ID.fullmatch(value) for value in self.installation_ids):
            raise ValueError(
                "FORGE_INSTALLATION_IDS must contain comma-separated installation ARIs"
            )
        if self.environment_type not in (None, "DEVELOPMENT", "STAGING", "PRODUCTION"):
            raise ValueError("FORGE_ENVIRONMENT_TYPE must be DEVELOPMENT, STAGING or PRODUCTION")


class InvalidFIT(Exception):
    pass


@dataclass(frozen=True)
class VerifiedFITContext:
    installation_id: str
    tenant_api_base_url: str | None
    expires_at: int
    principal: str | None
    settings_project: str | None = None


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _settings_project(app: dict[str, object], raw_context: object) -> str | None:
    context = _object(raw_context)
    module = _object(app.get("module"))
    extension = _object(context.get("extension"))
    project_id = _object(extension.get("project")).get("id")
    if (
        module.get("key") in (_SETTINGS_MODULE, _SETTINGS_ENDPOINT)
        and context.get("moduleKey") == _SETTINGS_MODULE
        and is_jira_id(project_id)
    ):
        return project_id
    return None


async def _fetch_keys() -> dict[str, jwt.PyJWK]:
    body = bytearray()
    async with (
        asyncio.timeout(JWKS_TIMEOUT),
        httpx2.AsyncClient(
            timeout=JWKS_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        ) as client,
        client.stream(
            "GET",
            FORGE_JWKS_URL,
            headers={"Accept-Encoding": "identity"},
        ) as response,
    ):
        response.raise_for_status()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > MAX_JWKS_BYTES:
                raise ValueError("Forge JWKS exceeds the response size limit")
            body.extend(chunk)

    document: object = json.loads(body)
    if not isinstance(document, dict):
        raise ValueError("Expected a Forge JWKS object")
    key_data: object = cast("dict[str, object]", document).get("keys")
    if not isinstance(key_data, list):
        raise ValueError("Expected a Forge JWKS keys array")

    keys: dict[str, jwt.PyJWK] = {}
    for item in cast("list[object]", key_data):
        if not isinstance(item, dict):
            continue
        jwk = cast("dict[str, Any]", item)
        kid: object = jwk.get("kid")
        if (
            not isinstance(kid, str)
            or not kid
            or jwk.get("kty") != "RSA"
            or jwk.get("use") != "sig"
            or jwk.get("alg") != FORGE_ALGORITHM
        ):
            continue
        if kid in keys:
            raise ValueError("Duplicate Forge signing key ID")
        keys[kid] = jwt.PyJWK.from_dict(
            jwk,
            algorithm=FORGE_ALGORITHM,
        )
    if not keys:
        raise ValueError("No supported Forge signing keys")
    return keys


class ForgeTokenVerifier:
    def __init__(self, config: ForgeAuthConfig) -> None:
        self.config = config
        self._keys: dict[str, jwt.PyJWK] = {}
        self._expires_at = 0.0
        self._retry_at = 0.0
        self._refresh_lock = asyncio.Lock()

    async def _signing_key(self, kid: str) -> jwt.PyJWK:
        key = self._keys.get(kid)
        if key is not None and monotonic() < self._expires_at:
            return key

        async with self._refresh_lock:
            now = monotonic()
            fresh = now < self._expires_at
            key = self._keys.get(kid) if fresh else None
            if key is not None:
                return key
            if now < self._retry_at:
                raise InvalidFIT

            try:
                keys = await _fetch_keys()
            except (
                httpx2.HTTPError,
                jwt.PyJWTError,
                ValueError,
                RecursionError,
                TimeoutError,
            ):
                self._retry_at = monotonic() + JWKS_RETRY_INTERVAL
                raise InvalidFIT from None

            now = monotonic()
            self._keys = keys
            self._expires_at = now + JWKS_TTL
            key = keys.get(kid)

            # Bound forced refreshes from arbitrary token key IDs.
            if fresh or key is None:
                self._retry_at = now + JWKS_RETRY_INTERVAL
            if key is None:
                raise InvalidFIT
            return key

    async def verify(self, token: str) -> VerifiedFITContext:
        try:
            header = jwt.get_unverified_header(token)
            kid: object = header.get("kid")
            if header.get("alg") != FORGE_ALGORITHM or not isinstance(kid, str) or not kid:
                raise InvalidFIT

            claims = jwt.decode(
                token,
                key=await self._signing_key(kid),
                algorithms=[FORGE_ALGORITHM],
                audience=self.config.app_id,
                issuer=FORGE_ISSUER,
                options={
                    "require": ["iss", "aud", "exp", "nbf", "app"],
                    "strict_aud": True,
                },
            )
        except (
            jwt.PyJWTError,
            TypeError,
            OverflowError,
            RecursionError,
            ValueError,
        ):
            raise InvalidFIT from None

        app: object = claims["app"]
        if (
            "icLabel" in claims
            or type(claims["exp"]) is not int
            or type(claims["nbf"]) is not int
            or not isinstance(app, dict)
        ):
            raise InvalidFIT

        app_claims = cast("dict[str, object]", app)
        installation_id = app_claims.get("installationId")
        nested_installation_id = _object(app_claims.get("installation")).get("id")
        tenant_api_base_url = app_claims.get("tenantApiBaseUrl")

        if (
            app_claims.get("id") != self.config.app_id
            or not isinstance(installation_id, str)
            or not _INSTALLATION_ID.fullmatch(installation_id)
            or (nested_installation_id is not None and nested_installation_id != installation_id)
            or (
                self.config.environment_type is not None
                and _object(app_claims.get("environment")).get("type")
                != self.config.environment_type
            )
        ):
            raise InvalidFIT

        principal: object = claims.get("principal")
        return VerifiedFITContext(
            installation_id,
            tenant_api_base_url if isinstance(tenant_api_base_url, str) else None,
            claims["exp"],
            principal if isinstance(principal, str) else None,
            _settings_project(app_claims, claims.get("context")),
        )


class A2AAuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        forge_auth: ForgeAuthConfig | None,
        managed: bool = False,
        capture_jira_credentials: bool = False,
        managed_request_scope: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> None:
        if forge_auth is not None and not managed and not forge_auth.installation_ids:
            raise ValueError("FORGE_INSTALLATION_IDS is required in Forge operator mode.")
        self.app = app
        self._managed = managed
        self.verifier = ForgeTokenVerifier(forge_auth) if forge_auth is not None else None
        self._capture_jira_credentials = capture_jira_credentials
        self._managed_request_scope = managed_request_scope

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self._managed and scope["method"] == "GET" and scope["path"] == "/healthz":
            # Uvicorn serves requests only after the database startup checks complete.
            await Response(status_code=200)(scope, receive, send)
            return

        # Keep credentials out of the SDK request context and downstream diagnostics.
        clean_headers: list[tuple[bytes, bytes]] = []
        authorization: list[bytes] = []

        for name, value in scope["headers"]:
            lower_name = name.lower()
            if lower_name == b"authorization":
                authorization.append(value)
            elif not lower_name.startswith(b"x-forge-oauth-"):
                clean_headers.append((name, value))

        clean_scope = {**scope, "headers": clean_headers}

        if self.verifier is None:
            peer = scope.get("client")
            if peer is None or not is_loopback(peer[0]):
                await JSONResponse(
                    {"detail": "Local access only"},
                    403,
                )(scope, receive, send)
                return

            clean_scope[_AUTHENTICATED_OWNER] = "local"

        else:
            reason = "invalid_authorization_header" if authorization else "missing_fit"

            try:
                if len(authorization) != 1 or len(authorization[0]) > MAX_AUTHORIZATION_BYTES:
                    raise InvalidFIT

                bearer = _BEARER.fullmatch(authorization[0])
                if bearer is None:
                    raise InvalidFIT

                reason = "invalid_fit"
                verified = await self.verifier.verify(bearer[1].decode("ascii"))

            except InvalidFIT:
                event(
                    "fit.authentication",
                    outcome="rejected",
                    reason=reason,
                )
                response = JSONResponse(
                    {"detail": "Invalid Forge invocation token"},
                    401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

            installations = self.verifier.config.installation_ids
            if installations and verified.installation_id not in installations:
                event(
                    "fit.authentication",
                    outcome="denied",
                    reason="installation_not_allowed",
                )
                response = JSONResponse(
                    {"detail": "Forge installation is not authorized"},
                    403,
                )
                await response(scope, receive, send)
                return

            clean_scope[_AUTHENTICATED_OWNER] = verified.installation_id
            clean_scope[_FIT_EXPIRY] = verified.expires_at
            event("fit.authentication", outcome="accepted")

            if self._managed and scope["path"].startswith(f"{SETTINGS_PREFIX}/"):
                if verified.settings_project is None or not verified.principal:
                    await JSONResponse(
                        {"detail": "Open PreFlight in the Jira project settings."}, 403
                    )(scope, receive, send)
                    return
                clean_scope[_SETTINGS_PROJECT] = verified.settings_project
                with jira_request(
                    verified.installation_id,
                    verified.tenant_api_base_url,
                    scope["headers"],
                    principal=verified.principal,
                ):
                    await self.app(clean_scope, receive, send)
                return

            if self._capture_jira_credentials and scope["method"] == "POST":
                with jira_request(
                    verified.installation_id,
                    verified.tenant_api_base_url,
                    scope["headers"],
                    principal=verified.principal,
                ):
                    if self._managed_request_scope is not None:
                        with self._managed_request_scope():
                            await self.app(clean_scope, receive, send)
                    else:
                        await self.app(clean_scope, receive, send)
                return

        await self.app(clean_scope, receive, send)


def settings_project(request: Request) -> str | None:
    project: object = request.scope.get(_SETTINGS_PROJECT)
    return project if is_jira_id(project) else None


class LocalCallContextBuilder(DefaultServerCallContextBuilder):
    def build(self, request: Request) -> ServerCallContext:
        owner: object = request.scope.get(_AUTHENTICATED_OWNER)
        if not isinstance(owner, str) or not owner:
            raise InternalError(message="Authenticated task owner is unavailable.")

        context = super().build(request)
        context.state[_AUTHENTICATED_OWNER] = owner
        return context


def authenticated_task_owner(context: ServerCallContext) -> str:
    owner: object = context.state.get(_AUTHENTICATED_OWNER)
    if not isinstance(owner, str) or not owner:
        raise InternalError(message="Authenticated task owner is unavailable.")
    return owner


class ForgeCallContextBuilder(LocalCallContextBuilder):
    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        context.tenant = authenticated_task_owner(context)
        context.state[_FIT_EXPIRY] = request.scope.get(_FIT_EXPIRY)
        return context


def forge_token_expiry(context: ServerCallContext) -> int:
    expiry: object = context.state.get(_FIT_EXPIRY)
    if not isinstance(expiry, int):
        raise InternalError(message="Verified Forge token expiry is unavailable.")
    return expiry
