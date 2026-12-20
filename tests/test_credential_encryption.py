import json
import pickle
from base64 import b64encode
from dataclasses import replace
from traceback import format_exception
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from preflight.repository_config.encryption import (
    CredentialAuthenticationError,
    CredentialContext,
    CredentialEncryptionError,
    CredentialEncryptionService,
    CredentialKeyConfigurationError,
    CredentialKeyUnavailable,
    CredentialPlaintext,
    EnvironmentCredentialKeyProvider,
)
from preflight.repository_config.models import (
    CredentialAuthType,
    EncryptedSecret,
    RepositoryProvider,
)

KEYS = "PREFLIGHT_CREDENTIAL_KEYS"
ACTIVE = "PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION"
PLAINTEXT = "synthetic credential for tests"


def key_config(keys: dict[int, bytes], active: int = 1) -> dict[str, str]:
    return {
        KEYS: json.dumps(
            {version: b64encode(key).decode("ascii") for version, key in keys.items()}
        ),
        ACTIVE: str(active),
    }


@pytest.fixture
def context() -> CredentialContext:
    return CredentialContext(
        "tenant-a", uuid4(), RepositoryProvider.GITHUB, CredentialAuthType.FINE_GRAINED_PAT
    )


@pytest.fixture
def service() -> CredentialEncryptionService:
    return CredentialEncryptionService(EnvironmentCredentialKeyProvider(key_config({1: b"a" * 32})))


@pytest.mark.parametrize("value", [PLAINTEXT, "synthétique-桜-🔑"])
def test_round_trip(service, context, value):
    first = service.encrypt(CredentialPlaintext(value), context)
    second = service.encrypt(CredentialPlaintext(value), context)
    assert len(first.nonce) == len(second.nonce) == 12
    assert len(first.encrypted_secret) == len(value.encode("utf-8")) + 16
    assert first.nonce != second.nonce
    assert first.encrypted_secret != second.encrypted_secret
    assert service.decrypt(first, context).reveal() == value
    assert service.decrypt(second, context).reveal() == value


def test_persisted_aad_wire_format(service):
    context = CredentialContext(
        'ténant,"a"', UUID("62c65182-17a8-410a-9687-f561b2da336b"), "github", "fine_grained_pat"
    )
    secret = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    aad = (
        r'["preflight.credential",1,"ténant,\"a\"",'
        '"62c65182-17a8-410a-9687-f561b2da336b","github","fine_grained_pat",1]'
    ).encode()
    assert (
        AESGCM(b"a" * 32).decrypt(secret.nonce, secret.encrypted_secret, aad) == PLAINTEXT.encode()
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("owner_id", "tenant-b"),
        ("credential_id", UUID(int=2)),
        ("provider", "other-provider"),
        ("auth_type", "other-auth"),
    ],
)
def test_context_substitution(service, context, field, value):
    secret = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    with pytest.raises(CredentialAuthenticationError, match="authentication failed"):
        service.decrypt(secret, replace(context, **{field: value}))


def test_wrong_key(service, context):
    wrong = CredentialEncryptionService(
        EnvironmentCredentialKeyProvider(key_config({1: b"b" * 32}))
    )
    secret = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    with pytest.raises(CredentialAuthenticationError, match="authentication failed"):
        wrong.decrypt(secret, context)


@pytest.mark.parametrize(
    ("field", "index"), [("encrypted_secret", 0), ("encrypted_secret", -1), ("nonce", 0)]
)
def test_tampering(service, context, field, index):
    secret = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    changed = bytearray(getattr(secret, field))
    changed[index] ^= 1
    with pytest.raises(CredentialAuthenticationError, match="authentication failed"):
        service.decrypt(replace(secret, **{field: bytes(changed)}), context)


@pytest.mark.parametrize(("cipher_size", "nonce_size"), [(17, 11), (17, 13), (15, 12), (16, 12)])
def test_malformed_encrypted_secret(service, context, cipher_size, nonce_size):
    with pytest.raises(CredentialAuthenticationError, match="format"):
        service.decrypt(EncryptedSecret(b"x" * cipher_size, b"y" * nonce_size, 1), context)


def test_authenticated_non_utf8_is_rejected(service, context):
    nonce = b"n" * 12
    ciphertext = AESGCM(b"a" * 32).encrypt(nonce, b"\xff", context.encode_aad(1))
    with pytest.raises(CredentialAuthenticationError, match="authentication failed") as captured:
        service.decrypt(EncryptedSecret(ciphertext, nonce, 1), context)
    assert captured.value.__context__ is None


def test_key_version_is_authenticated_even_when_keys_match(context):
    key = b"a" * 32
    service = CredentialEncryptionService(
        EnvironmentCredentialKeyProvider(key_config({1: key, 2: key}))
    )
    old = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    with pytest.raises(CredentialAuthenticationError, match="authentication failed"):
        service.decrypt(replace(old, key_version=2), context)


def test_version_selection_with_multiple_configured_keys(service, context):
    old = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    provider = EnvironmentCredentialKeyProvider(key_config({1: b"a" * 32, 2: b"b" * 32}, 2))
    current = CredentialEncryptionService(provider)
    new = current.encrypt(CredentialPlaintext(PLAINTEXT), context)
    assert new.key_version == provider.active_key_version == 2
    assert current.decrypt(old, context).reveal() == PLAINTEXT
    assert current.decrypt(new, context).reveal() == PLAINTEXT
    with pytest.raises(CredentialKeyUnavailable, match="unavailable"):
        service.decrypt(new, context)
    with pytest.raises(CredentialAuthenticationError):
        current.decrypt(replace(new, key_version=1), context)


def test_environment_is_loaded_only_when_requested(monkeypatch):
    monkeypatch.delenv(KEYS, raising=False)
    monkeypatch.delenv(ACTIVE, raising=False)
    with pytest.raises(CredentialKeyConfigurationError, match="required"):
        EnvironmentCredentialKeyProvider()
    for name, value in key_config({9: b"a" * 32}, 9).items():
        monkeypatch.setenv(name, value)
    provider = EnvironmentCredentialKeyProvider()
    monkeypatch.delenv(KEYS)
    assert provider.active_key_version == 9
    assert provider.get_key(9) == b"a" * 32


ENCODED = b64encode(b"a" * 32).decode("ascii")


@pytest.mark.parametrize(
    ("keys", "active"),
    [
        (None, "1"),
        (f'{{"1":"{ENCODED}"}}', None),
        ("", "1"),
        ("{synthetic secret in malformed JSON", "1"),
        ("[" * 2000, "1"),
        ("[]", "1"),
        ("{}", "1"),
        ('{"1":null}', "1"),
        ('{"1":"synthetic secret in malformed Base64!"}', "1"),
        ('{"1":"☀"}', "1"),
        ('{"1":"YQ=="}', "1"),
        (f'{{"1":"{ENCODED[:-1]}"}}', "1"),
        (f'{{"1":"{ENCODED[:-2]}F="}}', "1"),  # Noncanonical pad bits.
        (f'{{"1":"{ENCODED}","\\u0031":"{ENCODED}"}}', "1"),
        (f'{{"1":"{ENCODED}","01":"{ENCODED}"}}', "1"),
        (f'{{"0":"{ENCODED}"}}', "1"),
        (f'{{"2147483648":"{ENCODED}"}}', "1"),
        (f'{{"1":"{ENCODED}"}}', "\u0661"),
        (f'{{"1":"{ENCODED}"}}', " 1 "),
        (f'{{"1":"{ENCODED}"}}', "synthetic secret in active version"),
        (f'{{"1":"{ENCODED}"}}', "2"),
    ],
)
def test_malformed_environment_is_sanitized(keys, active, caplog):
    environ = {name: value for name, value in ((KEYS, keys), (ACTIVE, active)) if value is not None}
    with pytest.raises(CredentialKeyConfigurationError) as captured:
        EnvironmentCredentialKeyProvider(environ)
    assert captured.value.__context__ is None
    for output in (repr(captured.value), "".join(format_exception(captured.value)), caplog.text):
        assert ENCODED not in output and "synthetic secret" not in output


@pytest.mark.parametrize(("key", "version"), [(b"x" * 16, 1), (b"x" * 24, 1), (b"x" * 32, 0)])
def test_injected_provider_cannot_bypass_key_validation(context, key, version):
    class InvalidProvider:
        active_key_version = version

        def get_key(self, version: int) -> bytes:
            return key

    service = CredentialEncryptionService(InvalidProvider())
    with pytest.raises(CredentialKeyConfigurationError):
        service.encrypt(CredentialPlaintext(PLAINTEXT), context)


@pytest.mark.parametrize("plaintext", ["", "synthetic secret \ud800"])
def test_encryption_errors_are_sanitized(service, context, plaintext):
    with pytest.raises(CredentialEncryptionError) as captured:
        service.encrypt(CredentialPlaintext(plaintext), context)
    assert captured.value.__context__ is None
    assert "synthetic secret" not in "".join(format_exception(captured.value))


def test_secret_safe_representations_and_serialization(context, caplog):
    raw_key = b"disposable test key".ljust(32, b"x")
    provider = EnvironmentCredentialKeyProvider(key_config({1: raw_key}))
    service = CredentialEncryptionService(provider)
    secret = service.encrypt(CredentialPlaintext(PLAINTEXT), context)
    decrypted = service.decrypt(secret, context)
    for value in (provider, service, secret, decrypted):
        for rendered in (repr(value), str(value)):
            assert PLAINTEXT not in rendered
            assert raw_key.decode() not in rendered
            assert b64encode(raw_key).decode() not in rendered
            assert repr(secret.encrypted_secret) not in rendered
    with pytest.raises(TypeError) as captured:
        json.dumps(decrypted)
    assert PLAINTEXT not in str(captured.value)
    with pytest.raises(TypeError, match="cannot be serialized"):
        pickle.dumps(decrypted)
    assert PLAINTEXT not in caplog.text and raw_key.decode() not in caplog.text
