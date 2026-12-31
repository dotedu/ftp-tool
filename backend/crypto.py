"""Environment-key credential encryption (FILEFLOW_MASTER_KEY) using Fernet; no key files are persisted."""

from __future__ import annotations

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken

from .logging_setup import secret_registry

logger = logging.getLogger("fileflow.crypto")

ENC_PREFIX = "enc:v1:"
_PBKDF2_SALT = b"fileflow-master-key-v1"
_PBKDF2_ITERATIONS = 200_000


class CryptoError(RuntimeError):
    """Raised when encrypted credentials cannot be decrypted or the master key is missing/wrong."""


def _derive_fernet_key(master_key: str) -> bytes:
    candidate = master_key.strip()
    if len(candidate) == 44:
        try:
            raw = base64.urlsafe_b64decode(candidate.encode("ascii"))
            if len(raw) == 32:
                return candidate.encode("ascii")
        except Exception:
            pass
    derived = hashlib.pbkdf2_hmac(
        "sha256", candidate.encode("utf-8"), _PBKDF2_SALT, _PBKDF2_ITERATIONS, dklen=32
    )
    return base64.urlsafe_b64encode(derived)


def is_encrypted(value: str | None) -> bool:
    return bool(value) and isinstance(value, str) and value.startswith(ENC_PREFIX)


class CredentialCipher:
    def __init__(self, master_key: str | None) -> None:
        clean = (master_key or "").strip()
        self.enabled = bool(clean)
        self._fernet: Fernet | None = Fernet(_derive_fernet_key(clean)) if clean else None

    @classmethod
    def from_env(cls) -> "CredentialCipher":
        return cls(os.environ.get("FILEFLOW_MASTER_KEY"))

    def encrypt(self, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        if not self.enabled or self._fernet is None:
            return value
        if is_encrypted(value):
            return value
        token = self._fernet.encrypt(value.encode("utf-8")).decode("ascii")
        return f"{ENC_PREFIX}{token}"

    def decrypt(self, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        if not isinstance(value, str) or not value.startswith(ENC_PREFIX):
            return value
        if not self.enabled or self._fernet is None:
            raise CryptoError(
                "Database contains enc:v1: encrypted credentials but FILEFLOW_MASTER_KEY is not set"
            )
        token = value[len(ENC_PREFIX) :]
        try:
            plain = self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise CryptoError(
                "FILEFLOW_MASTER_KEY is incorrect or does not match the encrypted credentials in the database"
            ) from exc
        secret_registry.register(plain)
        return plain
