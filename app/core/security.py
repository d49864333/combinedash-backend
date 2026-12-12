import base64
import hashlib
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import bcrypt
import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config.settings import settings


def verify_password(plain_password: str, password_hash: str) -> bool:
    if not plain_password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:
        return False


def hash_password(plain_password: str) -> str:
    return bcrypt.hashpw(plain_password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")


def create_access_token(payload: Dict[str, Any], expires_minutes: int = 60) -> str:
    data = payload.copy()
    data["exp"] = datetime.now(timezone.utc) + timedelta(minutes=expires_minutes)
    return jwt.encode(data, settings.jwt_secret, algorithm="HS256")


def decode_access_token(token: str) -> Dict[str, Any]:
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])


def normalize_access_token(raw: Optional[str]) -> str:
    if not raw:
        return ""
    cleaned = str(raw).strip()
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith("'") and cleaned.endswith("'")):
        cleaned = cleaned[1:-1].strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def _gcm_key() -> bytes:
    raw = settings.token_encryption_key or "aminoid_default_key"
    return hashlib.sha256(raw.encode("utf-8")).digest()


def encrypt_token(plain: str) -> str:
    if not plain:
        return ""
    iv = os.urandom(12)
    aesgcm = AESGCM(_gcm_key())
    ct_and_tag = aesgcm.encrypt(iv, plain.encode("utf-8"), None)
    ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    return f"gcm:{iv.hex()}:{tag.hex()}:{ct.hex()}"


def _try_decrypt_fernet(token_str: str) -> Optional[str]:
    candidates = [
        settings.token_encryption_key,
        settings.jwt_secret,
        settings.JWT_SECRET,
        settings.AMINOID_JWT_SECRET,
    ]
    for raw_key in candidates:
        if not raw_key or not raw_key.strip():
            continue
        clean_key = raw_key.strip().strip("\"'")
        key_variants = []
        try:
            b = base64.urlsafe_b64decode(clean_key.encode("utf-8"))
            if len(b) == 32:
                key_variants.append(base64.urlsafe_b64encode(b))
        except Exception:
            pass
        key_variants.append(base64.urlsafe_b64encode(hashlib.sha256(clean_key.encode("utf-8")).digest()))
        for kv in key_variants:
            try:
                return Fernet(kv).decrypt(token_str.encode("utf-8")).decode("utf-8")
            except (InvalidToken, Exception):
                continue
    return None


def decrypt_token(stored: Optional[str]) -> str:
    if not stored:
        return ""
    cleaned = normalize_access_token(stored)
    if cleaned.startswith("gcm:"):
        try:
            _, iv_hex, tag_hex, data_hex = cleaned.split(":")
            iv = bytes.fromhex(iv_hex)
            tag = bytes.fromhex(tag_hex)
            ct = bytes.fromhex(data_hex)
            aesgcm = AESGCM(_gcm_key())
            plain = aesgcm.decrypt(iv, ct + tag, None).decode("utf-8")
            return normalize_access_token(plain)
        except Exception as exc:
            raise ValueError("Stored social access token could not be decrypted. Please reconnect the social account.") from exc
    if cleaned.startswith("gAAAAA"):
        plain = _try_decrypt_fernet(cleaned)
        if plain:
            return normalize_access_token(plain)
        raise ValueError("Instagram access token was encrypted with an incompatible legacy key and requires reconnection in Social Accounts.")
    return cleaned


def decrypt_smtp_password(stored: str) -> str:
    """Decrypts v1:<iv>:<tag>:<ct> AES-256-GCM credentials from smtp_accounts."""
    parts = stored.split(":")
    if len(parts) != 4 or parts[0] != "v1":
        raise ValueError("Stored SMTP credential cannot be decrypted")
    _, iv_hex, tag_hex, ct_hex = parts
    key = hashlib.sha256(settings.email_encryption_key.encode("utf-8")).digest()
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(bytes.fromhex(iv_hex), bytes.fromhex(ct_hex) + bytes.fromhex(tag_hex), None).decode("utf-8")
