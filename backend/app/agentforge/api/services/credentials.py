"""Authenticated encryption helpers for provider credentials."""

import base64
import binascii
import secrets
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Request


class CredentialConfigurationError(Exception):
    """Encryption is unavailable or stored ciphertext could not be authenticated."""


def _cipher(request: Request) -> AESGCM:
    setting = request.app.state.settings.credential_encryption_key
    if setting is None:
        raise CredentialConfigurationError
    try:
        key = base64.b64decode(
            setting.get_secret_value().encode("ascii"), altchars=b"-_", validate=True
        )
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise CredentialConfigurationError from exc
    if len(key) != 32:
        raise CredentialConfigurationError
    return AESGCM(key)


def _aad(workspace_id: UUID, provider: str) -> bytes:
    return f"agentforge:provider-credential:v1:{workspace_id}:{provider}".encode("ascii")


def encrypt_credential(
    request: Request, workspace_id: UUID, provider: str, value: str
) -> tuple[bytes, bytes]:
    cipher = _cipher(request)
    nonce = secrets.token_bytes(12)
    return nonce, cipher.encrypt(nonce, value.encode("utf-8"), _aad(workspace_id, provider))


def decrypt_credential(
    request: Request, workspace_id: UUID, provider: str, nonce: bytes, ciphertext: bytes
) -> str:
    try:
        return (
            _cipher(request)
            .decrypt(nonce, ciphertext, _aad(workspace_id, provider))
            .decode("utf-8")
        )
    except (InvalidTag, UnicodeDecodeError) as exc:
        raise CredentialConfigurationError from exc
