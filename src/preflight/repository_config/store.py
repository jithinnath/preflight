from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from preflight.repository_config.models import (
    Credential,
    CredentialAuthType,
    EncryptedSecret,
    Installation,
    InstallationStatus,
    Project,
    RepositoryBinding,
    RepositoryConnection,
    RepositoryConsent,
    RepositoryProvider,
)


class RepositoryConfigurationNotFound(LookupError):
    """The requested configuration record is absent for this owner."""


class RepositoryConfigurationConflict(ValueError):
    """A duplicate or a reference constraint prevented the write."""


class RepositoryConsentRequired(ValueError):
    """A new repository identity requires the current explicit consent."""


class InstallationSuspended(RuntimeError):
    """An operator disabled configuration for this installation."""


class RepositoryConfigurationPersistenceError(RuntimeError):
    """An operation failed at the database boundary."""


@dataclass(frozen=True)
class RepositoryConfigurationSnapshot:
    installation: Installation
    connection: RepositoryConnection
    credential: Credential
    secret: EncryptedSecret = field(repr=False)
    consent: RepositoryConsent | None = None


@dataclass(frozen=True)
class ProjectRepositorySettings:
    revision: str
    binding: RepositoryBinding | None
    consent: RepositoryConsent | None


class RepositoryConfigurationStore(Protocol):
    """Store detached, owner-scoped configuration records.

    Each write is atomic. Missing records raise RepositoryConfigurationNotFound.
    """

    async def get_repository_configuration_snapshot(
        self, owner_id: str, jira_project_id: str
    ) -> RepositoryConfigurationSnapshot:
        """Read the active installation's complete configuration from one snapshot.

        Raise RepositoryConfigurationNotFound if any record is absent or the installation
        is inactive. Close the storage transaction before returning.
        """
        ...

    async def get_repository_access(
        self, owner_id: str, jira_project_id: str
    ) -> tuple[RepositoryBinding, RepositoryConsent | None]:
        """Read an active connection and its current consent without loading secrets."""
        ...

    async def create_installation(
        self, owner_id: str, *, status: InstallationStatus = InstallationStatus.ACTIVE
    ) -> Installation: ...

    async def get_installation(self, owner_id: str) -> Installation: ...

    async def update_installation_status(
        self, owner_id: str, *, status: InstallationStatus
    ) -> Installation: ...

    async def register_project(self, owner_id: str, jira_project_id: str) -> Project: ...

    async def get_project(self, owner_id: str, jira_project_id: str) -> Project: ...

    async def create_credential(
        self,
        owner_id: str,
        credential_id: UUID,
        *,
        provider: RepositoryProvider,
        auth_type: CredentialAuthType,
        secret: EncryptedSecret,
    ) -> Credential: ...

    async def get_credential(self, owner_id: str, credential_id: UUID) -> Credential: ...

    async def get_credential_secret(
        self, owner_id: str, credential_id: UUID
    ) -> EncryptedSecret: ...

    async def replace_credential_secret(
        self, owner_id: str, credential_id: UUID, *, secret: EncryptedSecret
    ) -> Credential: ...

    async def delete_credential(self, owner_id: str, credential_id: UUID) -> None: ...

    async def create_repository_connection(
        self,
        owner_id: str,
        connection_id: UUID,
        *,
        jira_project_id: str,
        credential_id: UUID,
        provider: RepositoryProvider,
        repository_owner: str,
        repository_name: str,
    ) -> RepositoryConnection: ...

    async def get_repository_connection(
        self, owner_id: str, connection_id: UUID
    ) -> RepositoryConnection: ...

    async def get_repository_connection_for_project(
        self, owner_id: str, jira_project_id: str
    ) -> RepositoryConnection: ...

    async def update_repository_connection(
        self,
        owner_id: str,
        connection_id: UUID,
        *,
        jira_project_id: str,
        credential_id: UUID,
        provider: RepositoryProvider,
        repository_owner: str,
        repository_name: str,
    ) -> RepositoryConnection: ...

    async def delete_repository_connection(self, owner_id: str, connection_id: UUID) -> None: ...
