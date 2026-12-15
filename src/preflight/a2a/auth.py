import asyncio
import json
import re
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
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from preflight.diagnostics import event

# Forge Remote essentials specifies the endpoint and issuer. Its commercial JWKS
# advertises RSA signing keys with alg=RS256.
FORGE_JWKS_URL = "https://forge.cdn.prod.atlassian-dev.net/.well-known/jwks.json"
FORGE_ISSUER = "forge/invocation-token"
FORGE_ALGORITHM = "RS256"
JWKS_TIMEOUT = 5.0
JWKS_TTL = 300.0
JWKS_RETRY_INTERVAL = 10.0
MAX_JWKS_BYTES = 65_536
MAX_AUTHORIZATION_BYTES = 16_384

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_APP_ID = re.compile(rf"ari:cloud:ecosystem::app/{_UUID}")
_INSTALLATION_ID = re.compile(rf"ari:cloud:ecosystem::installation/{_UUID}")
_BEARER = re.compile(rb"Bearer +([a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+)", re.I)
_AUTHENTICATED_OWNER = "preflight.authenticated_owner"


def is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ForgeAuthConfig:
    app_id: str
    installation_ids: frozenset[str]

    def __post_init__(self) -> None:
        if not _APP_ID.fullmatch(self.app_id):
            raise ValueError("FORGE_APP_ID must be a full Forge app ARI")
        if not self.installation_ids or any(
            not _INSTALLATION_ID.fullmatch(value) for value in self.installation_ids
        ):
            raise ValueError(
                "FORGE_INSTALLATION_IDS must contain comma-separated installation ARIs"
            )


class InvalidFIT(Exception):
    pass


async def _fetch_keys() -> dict[str, jwt.PyJWK]:
    body = bytearray()
    async with (
        asyncio.timeout(JWKS_TIMEOUT),
        httpx2.AsyncClient(timeout=JWKS_TIMEOUT, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", FORGE_JWKS_URL, headers={"Accept-Encoding": "identity"}) as response,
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
        keys[kid] = jwt.PyJWK.from_dict(jwk, algorithm=FORGE_ALGORITHM)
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
            except (httpx2.HTTPError, jwt.PyJWTError, ValueError, RecursionError, TimeoutError):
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

    async def installation(self, token: str) -> str:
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
                options={"require": ["iss", "aud", "exp", "nbf", "app"], "strict_aud": True},
            )
        except (jwt.PyJWTError, TypeError, OverflowError, RecursionError, ValueError):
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
        if (
            app_claims.get("id") != self.config.app_id
            or not isinstance(installation_id, str)
            or not _INSTALLATION_ID.fullmatch(installation_id)
        ):
            raise InvalidFIT
        return installation_id


class A2AAuthMiddleware:
    def __init__(self, app: ASGIApp, *, forge_auth: ForgeAuthConfig | None) -> None:
        self.app = app
        self.verifier = ForgeTokenVerifier(forge_auth) if forge_auth is not None else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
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
                await JSONResponse({"detail": "Local access only"}, 403)(scope, receive, send)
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
                installation_id = await self.verifier.installation(bearer[1].decode("ascii"))
            except InvalidFIT:
                event("fit.authentication", outcome="rejected", reason=reason)
                response = JSONResponse(
                    {"detail": "Invalid Forge invocation token"},
                    401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
            if installation_id not in self.verifier.config.installation_ids:
                event("fit.authentication", outcome="denied", reason="installation_not_allowed")
                response = JSONResponse({"detail": "Forge installation is not authorized"}, 403)
                await response(scope, receive, send)
                return
            clean_scope[_AUTHENTICATED_OWNER] = installation_id
            event("fit.authentication", outcome="accepted")

        await self.app(clean_scope, receive, send)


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
        return context
