"""Forge Remote HTTP adapter for project settings operations."""

import asyncio
from uuid import UUID

from a2a.utils.errors import InvalidParamsError, UnsupportedOperationError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

from preflight.a2a.auth import ForgeCallContextBuilder, settings_project
from preflight.a2a.repository_onboarding import RepositoryOnboarding
from preflight.diagnostics import event
from preflight.mcp.github import GitHubRepository
from preflight.repository_config.encryption import CredentialPlaintext
from preflight.repository_config.github_validation import GitHubConnectionError
from preflight.repository_config.models import CONSENT_POLICY
from preflight.repository_config.store import (
    InstallationSuspended,
    ProjectRepositorySettings,
    RepositoryConfigurationConflict,
    RepositoryConfigurationNotFound,
    RepositoryConsentRequired,
)

_MAX_BODY_BYTES = 4096
_REQUEST_SECONDS = 18.0
_SETTINGS_HEADERS = {"Cache-Control": "private, no-store"}


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Candidate(_Payload):
    owner: str = Field(max_length=39)
    repo: str = Field(max_length=100)
    pat: SecretStr = Field(max_length=266)

    def connection(self) -> tuple[GitHubRepository, CredentialPlaintext]:
        # Prevent accidental duplication of a credential into persisted repository metadata.
        if self.repo.lower().startswith("github_pat_"):
            raise ValueError
        return GitHubRepository(self.owner, self.repo), CredentialPlaintext(
            self.pat.get_secret_value()
        )


class _Revision(_Payload):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$", max_length=64)


class _Save(_Candidate, _Revision):
    accepted_policy: str | None = Field(default=None, max_length=64)


class _Grant(_Revision):
    accepted_policy: str = Field(max_length=64)


class _Withdrawal(_Revision):
    consent_id: UUID


async def _read_payload(request: Request) -> bytearray:
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise ValueError
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > _MAX_BODY_BYTES:
            raise ValueError
        payload.extend(chunk)
    return payload


def _response(data: dict[str, object], status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=_SETTINGS_HEADERS)


def _settings(project_id: str, settings: ProjectRepositorySettings) -> JSONResponse:
    binding, consent = settings.binding, settings.consent
    return _response(
        {
            "project_id": project_id,
            "revision": settings.revision,
            "consent_policy": CONSENT_POLICY,
            "repository": (
                {"owner": binding.repository_owner, "repo": binding.repository_name}
                if binding is not None
                else None
            ),
            "consent": (
                {"id": str(consent.consent_id), "granted_at": consent.granted_at.isoformat()}
                if binding is not None and consent is not None and consent.authorizes(binding)
                else None
            ),
        }
    )


async def handle_repository_settings(
    request: Request, onboarding: RepositoryOnboarding
) -> JSONResponse:
    project_id = settings_project(request)
    if project_id is None:
        return _response({"detail": "Open PreFlight in the Jira project settings."}, 403)
    operation: object = request.path_params.get("operation")
    if operation not in ("status", "test", "save", "grant", "withdraw", "disconnect"):
        return _response({"detail": "Unknown repository operation."}, 404)
    if request.method != ("GET" if operation == "status" else "POST"):
        return _response({"detail": "Method is unavailable for this operation."}, 405)

    try:
        async with asyncio.timeout(_REQUEST_SECONDS):
            context = ForgeCallContextBuilder().build(request)
            if operation == "status":
                return _settings(project_id, await onboarding.project_settings(context, project_id))
            raw = await _read_payload(request)
            try:
                match operation:
                    case "test":
                        candidate = _Candidate.model_validate_json(raw)
                        repository, credential = candidate.connection()
                        await onboarding.test_connection(
                            context, project_id, repository, credential
                        )
                    case "save":
                        save = _Save.model_validate_json(raw)
                        repository, credential = save.connection()
                        await onboarding.save(
                            context,
                            project_id,
                            repository,
                            credential,
                            revision=save.revision,
                            accepted_policy=save.accepted_policy,
                        )
                    case "grant":
                        grant = _Grant.model_validate_json(raw)
                        await onboarding.grant(
                            context,
                            project_id,
                            accepted_policy=grant.accepted_policy,
                            revision=grant.revision,
                        )
                    case "withdraw":
                        withdraw = _Withdrawal.model_validate_json(raw)
                        await onboarding.withdraw(
                            context,
                            project_id,
                            consent_id=withdraw.consent_id,
                            revision=withdraw.revision,
                        )
                    case "disconnect":
                        disconnect = _Revision.model_validate_json(raw)
                        await onboarding.disconnect(
                            context, project_id, revision=disconnect.revision
                        )
            finally:
                raw.clear()
        return _response({"ok": True})
    except UnsupportedOperationError:
        return _response({"detail": "Jira project administrator access is required."}, 403)
    except InstallationSuspended:
        return _response({"detail": "This PreFlight installation is suspended."}, 403)
    except (RepositoryConfigurationConflict, RepositoryConfigurationNotFound):
        return _response({"detail": "Project settings changed. Refresh and try again."}, 409)
    except (RepositoryConsentRequired, InvalidParamsError):
        return _response({"detail": "Accept the current consent policy for this repository."}, 422)
    except GitHubConnectionError as exc:
        return _response({"detail": str(exc)}, 422)
    except (ValidationError, ValueError, RecursionError):
        return _response({"detail": "Check the repository and credential fields."}, 422)
    except TimeoutError:
        return _response(
            {"detail": "The request timed out. Refresh the settings before retrying."}, 504
        )
    except Exception:
        event("forge.repository_settings.failed")
        return _response({"detail": "PreFlight could not complete the settings request."}, 503)
