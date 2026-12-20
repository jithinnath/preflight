"""Repository lifecycle operations for a FIT-authenticated Jira administrator."""

from uuid import UUID, uuid4

from a2a.server.context import ServerCallContext
from a2a.utils.errors import InvalidParamsError, UnsupportedOperationError

from preflight.a2a.auth import authenticated_task_owner
from preflight.a2a.jira_authorization import ForgeJiraContextAuthorizer
from preflight.a2a.jira_credentials import take_jira_credentials
from preflight.mcp.github import GitHubRepository
from preflight.persistence.repository_config_store import PostgresRepositoryConfigurationStore
from preflight.repository_config.encryption import (
    CredentialContext,
    CredentialEncryptionService,
    CredentialPlaintext,
)
from preflight.repository_config.github_validation import validate_github_connection
from preflight.repository_config.models import (
    CONSENT_POLICY,
    CredentialAuthType,
    RepositoryBinding,
    RepositoryConsent,
    RepositoryProvider,
)
from preflight.repository_config.store import (
    ProjectRepositorySettings,
    RepositoryConfigurationConflict,
    RepositoryConfigurationNotFound,
    RepositoryConsentRequired,
)


class RepositoryOnboarding:
    """Expose configuration and consent only after live Jira admin authorization."""

    def __init__(
        self,
        configurations: PostgresRepositoryConfigurationStore,
        authorizer: ForgeJiraContextAuthorizer,
        encryption: CredentialEncryptionService | None = None,
    ) -> None:
        self._configurations = configurations
        self._authorizer = authorizer
        self._encryption = encryption

    async def status(
        self, context: ServerCallContext, project_id: str
    ) -> tuple[RepositoryBinding, RepositoryConsent | None]:
        owner, _ = await self._authorize(context, project_id)
        return await self._configurations.get_repository_access(owner, project_id)

    async def project_settings(
        self, context: ServerCallContext, project_id: str
    ) -> ProjectRepositorySettings:
        owner, _ = await self._authorize(context, project_id)
        return await self._configurations.get_project_settings(owner, project_id)

    async def test_connection(
        self,
        context: ServerCallContext,
        project_id: str,
        repository: GitHubRepository,
        credential: CredentialPlaintext,
    ) -> None:
        owner, _ = await self._authorize(context, project_id)
        await self._configurations.get_project_settings(owner, project_id)
        await validate_github_connection(repository, credential)

    async def save(
        self,
        context: ServerCallContext,
        project_id: str,
        repository: GitHubRepository,
        credential: CredentialPlaintext,
        *,
        revision: str,
        accepted_policy: str | None,
    ) -> None:
        owner, administrator = await self._authorize(context, project_id)
        current = await self._configurations.get_project_settings(owner, project_id)
        if current.revision != revision:
            raise RepositoryConfigurationConflict("The project settings have changed.")
        binding = current.binding
        same_repository = binding is not None and (
            binding.repository_owner.lower(),
            binding.repository_name.lower(),
        ) == (repository.owner.lower(), repository.repo.lower())
        if accepted_policy != CONSENT_POLICY and (
            accepted_policy is not None or not same_repository
        ):
            raise RepositoryConsentRequired(
                "Accept the current consent policy for this repository."
            )
        if self._encryption is None:
            raise RuntimeError("Repository credential encryption is unavailable.")
        await validate_github_connection(repository, credential)
        credential_id = uuid4()
        secret = self._encryption.encrypt(
            credential,
            CredentialContext(
                owner, credential_id, RepositoryProvider.GITHUB, CredentialAuthType.FINE_GRAINED_PAT
            ),
        )
        await self._configurations.save_project_repository(
            owner,
            project_id,
            revision=revision,
            repository_owner=repository.owner,
            repository_name=repository.repo,
            credential_id=credential_id,
            secret=secret,
            administrator=administrator,
            accept_consent=accepted_policy == CONSENT_POLICY,
        )

    async def grant(
        self,
        context: ServerCallContext,
        target: RepositoryBinding | str,
        *,
        accepted_policy: str,
        revision: str | None = None,
    ) -> RepositoryConsent:
        administrator, binding = await self._authorized_binding(context, target)
        if accepted_policy != CONSENT_POLICY:
            raise InvalidParamsError(
                message="Accept the current consent policy for this repository."
            )
        return await self._configurations.grant_repository_consent(
            binding, administrator=administrator, revision=revision
        )

    async def withdraw(
        self,
        context: ServerCallContext,
        target: RepositoryBinding | str,
        *,
        consent_id: UUID,
        revision: str | None = None,
    ) -> RepositoryConsent:
        administrator, binding = await self._authorized_binding(context, target)
        return await self._configurations.withdraw_repository_consent(
            binding, consent_id=consent_id, administrator=administrator, revision=revision
        )

    async def disconnect(
        self, context: ServerCallContext, project_id: str, *, revision: str
    ) -> None:
        owner, administrator = await self._authorize(context, project_id)
        await self._configurations.disconnect_project(
            owner, project_id, revision=revision, administrator=administrator
        )

    async def _authorized_binding(
        self, context: ServerCallContext, target: RepositoryBinding | str
    ) -> tuple[str, RepositoryBinding]:
        project_id = target if isinstance(target, str) else target.jira_project_id
        owner, administrator = await self._authorize(context, project_id)
        if isinstance(target, str):
            current = await self._configurations.get_project_settings(owner, project_id)
            if current.binding is None:
                raise RepositoryConfigurationNotFound("Active repository connection not found.")
            target = current.binding
        elif target.owner_id != owner:
            raise InvalidParamsError(message="The repository does not match.")
        return administrator, target

    async def _authorize(self, context: ServerCallContext, project_id: str) -> tuple[str, str]:
        try:
            owner = authenticated_task_owner(context)
            return owner, await self._authorizer.authorize_administrator(owner, project_id)
        except Exception:
            error = UnsupportedOperationError(message="Jira administrator authorization failed.")
        finally:
            take_jira_credentials()
        raise error
