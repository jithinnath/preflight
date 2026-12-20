import json
import pickle
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from preflight.repository_config.encryption import (
    CredentialContext,
    CredentialEncryptionService,
    CredentialPlaintext,
    EnvironmentCredentialKeyProvider,
)
from preflight.repository_config.models import (
    Credential,
    CredentialAuthType,
    Installation,
    InstallationStatus,
    RepositoryBinding,
    RepositoryConnection,
    RepositoryProvider,
)
from preflight.repository_config.resolver import (
    RepositoryBindingMismatch,
    RepositoryCredentialError,
    RepositoryResolutionError,
    RepositoryResolver,
    RepositoryUnavailable,
)
from preflight.repository_config.store import (
    RepositoryConfigurationNotFound,
    RepositoryConfigurationPersistenceError,
    RepositoryConfigurationSnapshot,
    RepositoryConfigurationStore,
)

pytestmark = pytest.mark.anyio

GITHUB = RepositoryProvider.GITHUB
PAT = CredentialAuthType.FINE_GRAINED_PAT
PLAINTEXT = "synthetic-token-for-resolver-tests"


@pytest.fixture
def configuration():
    now = datetime.now(UTC)
    metadata = Credential("tenant", uuid4(), GITHUB, PAT, 1, now, now)
    connection = RepositoryConnection(
        "tenant", uuid4(), "10001", metadata.credential_id, GITHUB, "org", "repo", now, now
    )
    installation = Installation("tenant", InstallationStatus.ACTIVE, now, now)
    encryption = CredentialEncryptionService(
        EnvironmentCredentialKeyProvider(
            {
                "PREFLIGHT_CREDENTIAL_KEYS": '{"1":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}',
                "PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION": "1",
            }
        )
    )
    context = CredentialContext("tenant", metadata.credential_id, GITHUB, PAT)
    secret = encryption.encrypt(CredentialPlaintext(PLAINTEXT), context)
    return RepositoryConfigurationSnapshot(installation, connection, metadata, secret), encryption


@pytest.fixture
def resolver(configuration):
    snapshot, encryption = configuration
    store = Mock(spec=RepositoryConfigurationStore)
    store.get_repository_configuration_snapshot.return_value = snapshot
    decryptor = Mock(spec=CredentialEncryptionService, wraps=encryption)
    return RepositoryResolver(store, decryptor), store, decryptor


async def test_resolve_and_round_trip_binding(configuration, resolver, caplog):
    snapshot, _ = configuration
    resolver, store, decryptor = resolver
    result = await resolver.resolve("tenant", "10001")
    store.get_repository_configuration_snapshot.assert_awaited_once_with("tenant", "10001")
    decryptor.decrypt.assert_called_once_with(
        snapshot.secret, CredentialContext("tenant", snapshot.credential.credential_id, GITHUB, PAT)
    )
    assert result.auth_type is PAT
    assert result.credential.reveal() == PLAINTEXT
    assert PLAINTEXT not in repr(result)
    assert PLAINTEXT not in str(result.credential)
    assert PLAINTEXT not in caplog.text
    with pytest.raises(TypeError, match="cannot be serialized"):
        pickle.dumps(result)

    encoded = result.binding.model_dump_json()
    assert json.loads(encoded) == {
        "owner_id": "tenant",
        "jira_project_id": "10001",
        "connection_id": str(snapshot.connection.connection_id),
        "provider": "github",
        "repository_owner": "org",
        "repository_name": "repo",
    }
    binding = RepositoryBinding.model_validate_json(encoded)
    with pytest.raises(ValidationError, match="frozen"):
        binding.repository_name = "changed"
    with pytest.raises(ValidationError) as error:
        RepositoryBinding.model_validate(json.loads(encoded) | {"credential": PLAINTEXT})
    assert PLAINTEXT not in str(error.value)
    assert (await resolver.resolve("tenant", "10001", binding=binding)).binding == binding


async def test_binding_cannot_select_tenant_or_project(resolver):
    resolver, store, decryptor = resolver
    binding = (await resolver.resolve("tenant", "10001")).binding
    store.reset_mock()
    decryptor.reset_mock()
    for owner, project in (("other-tenant", "10001"), ("tenant", "10002")):
        with pytest.raises(RepositoryBindingMismatch):
            await resolver.resolve(owner, project, binding=binding)
    store.get_repository_configuration_snapshot.assert_not_awaited()
    decryptor.decrypt.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (RepositoryConfigurationNotFound, RepositoryUnavailable),
        (RepositoryConfigurationPersistenceError, RepositoryResolutionError),
    ],
)
async def test_store_failures_are_sanitized(resolver, failure, expected):
    resolver, store, decryptor = resolver
    store.get_repository_configuration_snapshot.side_effect = failure(PLAINTEXT)
    with pytest.raises(expected) as error:
        await resolver.resolve("tenant", "10001")
    assert PLAINTEXT not in str(error.value)
    assert error.value.__context__ is None
    decryptor.decrypt.assert_not_called()


@pytest.mark.parametrize("invalid_scope", ["installation", "tenant", "project"])
async def test_reject_inactive_or_wrong_scope_snapshot(configuration, resolver, invalid_scope):
    snapshot, _ = configuration
    resolver, store, decryptor = resolver
    invalid = {
        "installation": replace(
            snapshot,
            installation=replace(snapshot.installation, status=InstallationStatus.SUSPENDED),
        ),
        "tenant": replace(snapshot, connection=replace(snapshot.connection, owner_id="foreign")),
        "project": replace(
            snapshot, connection=replace(snapshot.connection, jira_project_id="10002")
        ),
    }
    store.get_repository_configuration_snapshot.return_value = invalid[invalid_scope]
    with pytest.raises(RepositoryUnavailable):
        await resolver.resolve("tenant", "10001")
    decryptor.decrypt.assert_not_called()


@pytest.mark.parametrize("field", ["owner_id", "credential_id", "key_version"])
async def test_reject_inconsistent_credential_before_decrypt(configuration, resolver, field):
    snapshot, _ = configuration
    resolver, store, decryptor = resolver
    invalid = {"owner_id": "foreign", "credential_id": uuid4(), "key_version": 2}
    store.get_repository_configuration_snapshot.return_value = replace(
        snapshot, credential=replace(snapshot.credential, **{field: invalid[field]})
    )
    with pytest.raises(RepositoryCredentialError, match="incompatible"):
        await resolver.resolve("tenant", "10001")
    decryptor.decrypt.assert_not_called()


async def test_tampered_ciphertext_fails_closed(configuration, resolver):
    snapshot, _ = configuration
    resolver, store, _ = resolver
    original = snapshot.secret.encrypted_secret
    secret = replace(snapshot.secret, encrypted_secret=bytes([original[0] ^ 1]) + original[1:])
    store.get_repository_configuration_snapshot.return_value = replace(snapshot, secret=secret)
    with pytest.raises(RepositoryCredentialError, match="could not be decrypted") as error:
        await resolver.resolve("tenant", "10001")
    assert error.value.__context__ is None
