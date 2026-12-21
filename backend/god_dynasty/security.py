from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class PersonalDataError(ValueError):
    """Raised when encrypted personal data cannot be decoded safely."""


class PersonalDataCipher:
    """Authenticated encryption for application form data and sensitive notes."""

    def __init__(self, key: str | bytes) -> None:
        encoded_key = key.encode("ascii") if isinstance(key, str) else key
        try:
            self._fernet = Fernet(encoded_key)
        except (ValueError, TypeError) as exc:
            raise PersonalDataError("invalid personal-data encryption key") from exc

    def encrypt_mapping(self, value: Mapping[str, Any]) -> bytes:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return self.encrypt_bytes(payload)

    def encrypt_bytes(self, value: bytes) -> bytes:
        return self._fernet.encrypt(value)

    def decrypt_bytes(self, token: bytes | str) -> bytes:
        encoded = token.encode("ascii") if isinstance(token, str) else token
        try:
            return self._fernet.decrypt(encoded)
        except (InvalidToken, TypeError) as exc:
            raise PersonalDataError("personal data is corrupt or was encrypted with another key") from exc

    def decrypt_mapping(self, token: bytes | str) -> dict[str, Any]:
        try:
            raw = self.decrypt_bytes(token)
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PersonalDataError("personal data is corrupt or was encrypted with another key") from exc
        if not isinstance(decoded, dict):
            raise PersonalDataError("personal data payload must be an object")
        return decoded
