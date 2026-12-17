from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from .config import DATA_ENCRYPTION_KEY, SESSION_SECRET

ENC_PREFIX = "enc:v1:"


@lru_cache(maxsize=4)
def _build_fernet(secret_seed: str) -> Fernet:
    raw_seed = (secret_seed or "change-me-before-production").encode("utf-8")
    digest = hashlib.sha256(b"nat-webui-fernet-v1:" + raw_seed).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def _get_fernet() -> Fernet:
    seed = DATA_ENCRYPTION_KEY.strip() or SESSION_SECRET
    return _build_fernet(seed)


def is_encrypted(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def encrypt_secret(plaintext: str | None) -> str:
    value = str(plaintext or "")
    if not value:
        return ""
    if is_encrypted(value):
        return value
    token = _get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt_secret(value: str | None) -> str:
    raw = str(value or "")
    if not raw or not is_encrypted(raw):
        return raw
    token = raw[len(ENC_PREFIX):].encode("ascii")
    try:
        return _get_fernet().decrypt(token).decode("utf-8")
    except (InvalidToken, ValueError):
        # Fallback if key was rotated without re-encrypting existing rows
        return raw
