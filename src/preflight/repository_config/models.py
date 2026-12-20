from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator


class InstallationStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class RepositoryProvider(StrEnum):
    GITHUB = "github"


class CredentialAuthType(StrEnum):
    FINE_GRAINED_PAT = "fine_grained_pat"


def _require_identifier(value: str, name: str) -> None:
    if not value.strip() or "\x00" in value:
        raise ValueError(f"{name} must be nonblank and cannot contain NUL.")


def _require_type(value: object, expected: type, message: str) -> None:
    if not isinstance(value, expected):
        raise ValueError(message)


def _require_aware(*timestamps: datetime) -> None:
    if any(timestamp.utcoffset() is None for timestamp in timestamps):
        raise ValueError("Configuration timestamps must be timezone-aware.")


def require_key_version(key_version: int) -> None:
    if type(key_version) is not int or not 1 <= key_version <= 2**31 - 1:
        raise ValueError("Key version must be a positive 32-bit integer.")


@dataclass(frozen=True)
class Installation:
    owner_id: str
    status: InstallationStatus
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_identifier(self.owner_id, "Installation owner ID")
        _require_type(self.status, InstallationStatus, "Invalid installation status.")
        _require_aware(self.created_at, self.updated_at)


@dataclass(frozen=True)
class Project:
    owner_id: str
    jira_project_id: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_identifier(self.owner_id, "Installation owner ID")
        _require_identifier(self.jira_project_id, "Jira project ID")
        _require_aware(self.created_at, self.updated_at)


@dataclass(frozen=True)
class EncryptedSecret:
    encrypted_secret: bytes = field(repr=False)
    nonce: bytes = field(repr=False)
    key_version: int

    def __post_init__(self) -> None:
        _require_type(self.encrypted_secret, bytes, "Encrypted secret must be nonempty bytes.")
        if not self.encrypted_secret:
            raise ValueError("Encrypted secret must be nonempty bytes.")
        _require_type(self.nonce, bytes, "Nonce must be nonempty bytes.")
        if not self.nonce:
            raise ValueError("Nonce must be nonempty bytes.")
        require_key_version(self.key_version)


@dataclass(frozen=True)
class Credential:
    """Credential metadata. Retrieve the encrypted secret through an explicit store call."""

    owner_id: str
    credential_id: UUID
    provider: RepositoryProvider
    auth_type: CredentialAuthType
    key_version: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_identifier(self.owner_id, "Installation owner ID")
        _require_type(self.credential_id, UUID, "Credential ID must be a UUID.")
        _require_type(self.provider, RepositoryProvider, "Invalid repository provider.")
        _require_type(self.auth_type, CredentialAuthType, "Invalid credential authentication type.")
        require_key_version(self.key_version)
        _require_aware(self.created_at, self.updated_at)


@dataclass(frozen=True)
class RepositoryConnection:
    owner_id: str
    connection_id: UUID
    jira_project_id: str
    credential_id: UUID
    provider: RepositoryProvider
    repository_owner: str
    repository_name: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_identifier(self.owner_id, "Installation owner ID")
        _require_identifier(self.jira_project_id, "Jira project ID")
        _require_identifier(self.repository_owner, "Repository owner")
        _require_identifier(self.repository_name, "Repository name")
        _require_type(self.connection_id, UUID, "Connection ID must be a UUID.")
        _require_type(self.credential_id, UUID, "Credential ID must be a UUID.")
        _require_type(self.provider, RepositoryProvider, "Invalid repository provider.")
        _require_aware(self.created_at, self.updated_at)


class RepositoryBinding(BaseModel):
    """Repository identity retained across analysis rounds."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    owner_id: str
    jira_project_id: str
    connection_id: UUID
    provider: RepositoryProvider
    repository_owner: str
    repository_name: str

    @field_validator("owner_id", "jira_project_id", "repository_owner", "repository_name")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        _require_identifier(value, "Repository binding identifier")
        return value

    @classmethod
    def from_connection(cls, connection: RepositoryConnection) -> "RepositoryBinding":
        return cls(
            owner_id=connection.owner_id,
            jira_project_id=connection.jira_project_id,
            connection_id=connection.connection_id,
            provider=connection.provider,
            repository_owner=connection.repository_owner,
            repository_name=connection.repository_name,
        )


CONSENT_POLICY = "jira-project-repository-analysis-v1"


@dataclass(frozen=True)
class RepositoryConsent:
    consent_id: UUID
    binding: RepositoryBinding
    policy: str
    granted_by: str
    granted_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None
    revocation_reason: str | None

    def authorizes(self, binding: RepositoryBinding) -> bool:
        return self.revoked_at is None and self.policy == CONSENT_POLICY and self.binding == binding
