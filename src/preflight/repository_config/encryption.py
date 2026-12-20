"""Authenticated encryption for stored repository credentials."""

import json
import os
import re
from base64 import b64decode, b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Never, Protocol, SupportsIndex, cast
from uuid import UUID

from cryptography.exceptions import InternalError, InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from preflight.repository_config.models import EncryptedSecret, require_key_version

_KEY_BYTES = 32
_NONCE_BYTES = 12
_TAG_BYTES = 16
_VERSION_PATTERN = re.compile(r"[1-9][0-9]{0,9}")


class CredentialCryptoError(RuntimeError):
    """A credential encryption or key-management operation failed."""


class CredentialEncryptionError(CredentialCryptoError):
    """A credential could not be encrypted."""


class CredentialAuthenticationError(CredentialCryptoError):
    """The stored credential could not be authenticated and decoded."""


class CredentialKeyUnavailable(CredentialCryptoError):
    """The provider has no key for the requested version."""


class CredentialKeyConfigurationError(CredentialCryptoError):
    """Encryption was requested with invalid or missing key configuration."""


class CredentialKeyProvider(Protocol):
    @property
    def active_key_version(self) -> int: ...

    def get_key(self, version: int) -> bytes:
        """Return a 32-byte key or raise CredentialKeyUnavailable."""
        ...


class EnvironmentCredentialKeyProvider:
    """Validate and snapshot the process environment when explicitly constructed."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        environ = os.environ if environ is None else environ
        raw_keys = environ.get("PREFLIGHT_CREDENTIAL_KEYS")
        raw_active = environ.get("PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION")
        if not raw_keys or not raw_active:
            raise CredentialKeyConfigurationError(
                "Both PREFLIGHT_CREDENTIAL_KEYS and PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION "
                "are required."
            )
        try:
            keys = _parse_keys(raw_keys)
            active_version = _parse_version(raw_active)
        except (ValueError, RecursionError):
            pass
        else:
            if active_version not in keys:
                raise CredentialKeyConfigurationError(
                    "The active credential key is not configured."
                )
            self._keys = keys
            self._active_version = active_version
            return
        raise CredentialKeyConfigurationError("Invalid credential key configuration.")

    @property
    def active_key_version(self) -> int:
        return self._active_version

    def get_key(self, version: int) -> bytes:
        key = self._keys.get(version)
        if key is None:
            raise CredentialKeyUnavailable("The requested credential key is unavailable.")
        return key


def _parse_version(raw: str) -> int:
    if not _VERSION_PATTERN.fullmatch(raw):
        raise ValueError
    version = int(raw)
    require_key_version(version)
    return version


def _unique_members(items: list[tuple[str, object]]) -> dict[str, object]:
    members = dict(items)
    if len(members) != len(items):
        raise ValueError
    return members


def _parse_keys(raw: str) -> dict[int, bytes]:
    members: object = json.loads(raw, object_pairs_hook=_unique_members)
    if not isinstance(members, dict) or not members:
        raise ValueError
    keys: dict[int, bytes] = {}
    for version, encoded in cast(dict[object, object], members).items():
        if not isinstance(version, str) or not isinstance(encoded, str):
            raise ValueError
        key = b64decode(encoded, validate=True)
        if len(key) != _KEY_BYTES or b64encode(key).decode("ascii") != encoded:
            raise ValueError
        keys[_parse_version(version)] = key
    return keys


@dataclass(frozen=True)
class CredentialContext:
    owner_id: str
    credential_id: UUID
    provider: str
    auth_type: str

    def encode_aad(self, key_version: int) -> bytes:
        return json.dumps(
            (
                "preflight.credential",
                1,
                self.owner_id,
                str(self.credential_id),
                self.provider,
                self.auth_type,
                key_version,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")


class CredentialPlaintext:
    """A credential whose text is accessible only through an explicit reveal call."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "CredentialPlaintext(<redacted>)"

    def __reduce_ex__(self, protocol: SupportsIndex) -> Never:
        raise TypeError("Credential plaintext cannot be serialized.")


class CredentialEncryptionService:
    def __init__(self, keys: CredentialKeyProvider) -> None:
        self._keys = keys

    def encrypt(
        self, plaintext: CredentialPlaintext, context: CredentialContext
    ) -> EncryptedSecret:
        if not plaintext.reveal():
            raise CredentialEncryptionError("Credential plaintext must be nonempty.")
        version = self._keys.active_key_version
        key = self._get_key(version)
        try:
            aad = context.encode_aad(version)
            nonce = os.urandom(_NONCE_BYTES)
            ciphertext = AESGCM(key).encrypt(nonce, plaintext.reveal().encode("utf-8"), aad)
            return EncryptedSecret(ciphertext, nonce, version)
        except (ValueError, OverflowError, OSError, UnsupportedAlgorithm, InternalError):
            pass
        raise CredentialEncryptionError("Credential encryption failed.")

    def decrypt(self, secret: EncryptedSecret, context: CredentialContext) -> CredentialPlaintext:
        if len(secret.nonce) != _NONCE_BYTES or len(secret.encrypted_secret) <= _TAG_BYTES:
            raise CredentialAuthenticationError("Invalid encrypted credential format.")
        key = self._get_key(secret.key_version)
        try:
            aad = context.encode_aad(secret.key_version)
            return CredentialPlaintext(
                AESGCM(key).decrypt(secret.nonce, secret.encrypted_secret, aad).decode("utf-8")
            )
        except (InvalidTag, ValueError, OverflowError, UnsupportedAlgorithm, InternalError):
            pass
        raise CredentialAuthenticationError("Credential authentication failed.")

    def _get_key(self, version: int) -> bytes:
        try:
            require_key_version(version)
        except ValueError:
            pass
        else:
            key = self._keys.get_key(version)
            if type(key) is bytes and len(key) == _KEY_BYTES:
                return key
        raise CredentialKeyConfigurationError("Invalid credential key supplied by the provider.")
