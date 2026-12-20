"""Resolve managed repository credentials for a trusted, authorized caller."""

from dataclasses import dataclass, field

from preflight.repository_config.encryption import (
    CredentialContext,
    CredentialCryptoError,
    CredentialEncryptionService,
    CredentialPlaintext,
)
from preflight.repository_config.models import (
    CredentialAuthType,
    InstallationStatus,
    RepositoryBinding,
    RepositoryProvider,
)
from preflight.repository_config.store import (
    RepositoryConfigurationNotFound,
    RepositoryConfigurationPersistenceError,
    RepositoryConfigurationSnapshot,
    RepositoryConfigurationStore,
)


class RepositoryResolutionError(RuntimeError):
    """Managed repository resolution failed."""


class RepositoryUnavailable(RepositoryResolutionError):
    """An active, complete configuration is unavailable for the project."""


class RepositoryBindingMismatch(RepositoryResolutionError):
    """The binding does not match the authorized scope or current repository."""


class RepositoryCredentialError(RepositoryResolutionError):
    """The associated credential is incompatible or cannot be decrypted."""


@dataclass(frozen=True)
class ResolvedRepository:
    binding: RepositoryBinding
    auth_type: CredentialAuthType
    credential: CredentialPlaintext = field(repr=False)


class RepositoryResolver:
    def __init__(
        self,
        store: RepositoryConfigurationStore,
        encryption: CredentialEncryptionService,
        *,
        require_consent: bool = False,
    ) -> None:
        self._store = store
        self._encryption = encryption
        self._require_consent = require_consent

    async def check_access(self, binding: RepositoryBinding) -> None:
        """Authorize reading saved results without retrieving a repository credential."""
        try:
            current, consent = await self._store.get_repository_access(
                binding.owner_id, binding.jira_project_id
            )
        except RepositoryConfigurationNotFound:
            error = RepositoryUnavailable("Active repository configuration is unavailable.")
        except RepositoryConfigurationPersistenceError:
            error = RepositoryResolutionError("Repository configuration could not be read.")
        else:
            if current != binding:
                raise RepositoryBindingMismatch("Repository connection changed since it was bound.")
            if consent is None or not consent.authorizes(binding):
                raise RepositoryUnavailable("Repository delegation is unavailable.")
            return
        raise error

    async def resolve(
        self, owner_id: str, jira_project_id: str, *, binding: RepositoryBinding | None = None
    ) -> ResolvedRepository:
        """Resolve a new or saved binding within the caller's independently authorized scope."""
        if binding is not None and (binding.owner_id, binding.jira_project_id) != (
            owner_id,
            jira_project_id,
        ):
            raise RepositoryBindingMismatch("Repository binding does not match the project scope.")

        try:
            snapshot = await self._store.get_repository_configuration_snapshot(
                owner_id, jira_project_id
            )
        except RepositoryConfigurationNotFound:
            error = RepositoryUnavailable("Active repository configuration is unavailable.")
        except RepositoryConfigurationPersistenceError:
            error = RepositoryResolutionError("Repository configuration could not be read.")
        else:
            return self._resolve_snapshot(snapshot, owner_id, jira_project_id, binding)
        raise error

    def _resolve_snapshot(
        self,
        snapshot: RepositoryConfigurationSnapshot,
        owner_id: str,
        jira_project_id: str,
        binding: RepositoryBinding | None,
    ) -> ResolvedRepository:
        installation, connection, credential = (
            snapshot.installation,
            snapshot.connection,
            snapshot.credential,
        )
        if (
            installation.status is not InstallationStatus.ACTIVE
            or installation.owner_id != owner_id
            or connection.owner_id != owner_id
            or connection.jira_project_id != jira_project_id
        ):
            raise RepositoryUnavailable("Active repository configuration is unavailable.")

        current = RepositoryBinding.from_connection(connection)
        if binding is not None and current != binding:
            raise RepositoryBindingMismatch("Repository connection changed since it was bound.")

        if self._require_consent and (
            snapshot.consent is None or not snapshot.consent.authorizes(current)
        ):
            raise RepositoryUnavailable("Repository delegation is unavailable.")

        if (
            credential.owner_id != connection.owner_id
            or credential.credential_id != connection.credential_id
            or credential.provider is not connection.provider
            or credential.key_version != snapshot.secret.key_version
            or (connection.provider, credential.auth_type)
            != (RepositoryProvider.GITHUB, CredentialAuthType.FINE_GRAINED_PAT)
        ):
            raise RepositoryCredentialError("Repository credential is incompatible.")

        context = CredentialContext(
            credential.owner_id, credential.credential_id, credential.provider, credential.auth_type
        )
        try:
            plaintext = self._encryption.decrypt(snapshot.secret, context)
        except CredentialCryptoError:
            pass
        else:
            return ResolvedRepository(current, credential.auth_type, plaintext)
        raise RepositoryCredentialError("Repository credential could not be decrypted.")
