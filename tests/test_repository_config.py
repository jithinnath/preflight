from dataclasses import fields, replace
from datetime import UTC, datetime, tzinfo
from uuid import uuid4

import pytest

from preflight.repository_config.models import (
    Credential,
    CredentialAuthType,
    EncryptedSecret,
    Installation,
    InstallationStatus,
    Project,
    RepositoryConnection,
    RepositoryProvider,
)

NOW = datetime.now(UTC)
GITHUB = RepositoryProvider.GITHUB
PAT = CredentialAuthType.FINE_GRAINED_PAT
INSTALLATION = Installation("tenant", InstallationStatus.ACTIVE, NOW, NOW)
PROJECT = Project("tenant", "JIRA", NOW, NOW)
CREDENTIAL = Credential("tenant", uuid4(), GITHUB, PAT, 1, NOW, NOW)
CONNECTION = RepositoryConnection(
    "tenant", uuid4(), "JIRA", CREDENTIAL.credential_id, GITHUB, "team", "repo", NOW, NOW
)
SECRET = EncryptedSecret(b"opaque ciphertext", b"opaque nonce", 1)


def test_credential_metadata_and_secret_repr():
    assert {"encrypted_secret", "nonce"}.isdisjoint(field.name for field in fields(CREDENTIAL))
    assert repr(SECRET) == "EncryptedSecret(key_version=1)"
    assert replace(SECRET, nonce=b"different nonce") != SECRET


@pytest.mark.parametrize(
    ("record", "field", "value", "message"),
    [
        (INSTALLATION, "owner_id", "", "owner ID"),
        (INSTALLATION, "status", "disabled", "installation status"),
        (INSTALLATION, "status", "active", "installation status"),
        (PROJECT, "owner_id", "\t", "owner ID"),
        (PROJECT, "jira_project_id", " \r\n", "Jira project ID"),
        (PROJECT, "jira_project_id", "JIRA\x00", "NUL"),
        (CREDENTIAL, "owner_id", "\t", "owner ID"),
        (CREDENTIAL, "credential_id", "a uuid", "Credential ID"),
        (CREDENTIAL, "provider", "gitlab", "repository provider"),
        (CREDENTIAL, "auth_type", "classic_pat", "authentication type"),
        (CREDENTIAL, "key_version", 0, "Key version"),
        (CONNECTION, "owner_id", " ", "owner ID"),
        (CONNECTION, "connection_id", None, "Connection ID"),
        (CONNECTION, "credential_id", 3, "Credential ID"),
        (CONNECTION, "jira_project_id", "", "Jira project ID"),
        (CONNECTION, "repository_owner", "", "Repository owner"),
        (CONNECTION, "repository_name", "  ", "Repository name"),
        (CONNECTION, "provider", "gitlab", "repository provider"),
        (SECRET, "encrypted_secret", b"", "Encrypted secret"),
        (SECRET, "encrypted_secret", bytearray(b"opaque"), "Encrypted secret"),
        (SECRET, "nonce", b"", "Nonce"),
        (SECRET, "nonce", "nonce", "Nonce"),
        (SECRET, "key_version", -1, "Key version"),
        (SECRET, "key_version", True, "Key version"),
        (SECRET, "key_version", 2**31, "Key version"),
    ],
)
def test_domain_rejects_invalid_values(record, field, value, message):
    with pytest.raises(ValueError, match=message):
        replace(record, **{field: value})


@pytest.mark.parametrize("record", [INSTALLATION, PROJECT, CREDENTIAL, CONNECTION])
@pytest.mark.parametrize("field", ["created_at", "updated_at"])
def test_domain_rejects_naive_timestamps(record, field):
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(record, **{field: NOW.replace(tzinfo=None)})


def test_timestamp_requires_offset():
    class NoOffset(tzinfo):
        def utcoffset(self, dt):
            return None

    with pytest.raises(ValueError, match="timezone-aware"):
        replace(INSTALLATION, created_at=NOW.replace(tzinfo=NoOffset()))
