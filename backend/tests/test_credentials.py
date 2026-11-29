import base64
from uuid import uuid4

import pytest
from agentforge.api.services.credentials import (
    CredentialConfigurationError,
    decrypt_credential,
    encrypt_credential,
)
from agentforge.config.settings import Settings
from agentforge.main import create_app
from fastapi import Request
from pydantic import SecretStr


def _request(key: str | None) -> Request:
    settings = Settings(
        _env_file=None,
        credential_encryption_key=SecretStr(key) if key is not None else None,
    )
    application = create_app(settings)
    return Request(
        {"type": "http", "method": "POST", "path": "/", "headers": [], "app": application}
    )


def test_credential_round_trip_is_authenticated_and_workspace_bound() -> None:
    key = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")
    request = _request(key)
    first_workspace, other_workspace = uuid4(), uuid4()
    nonce, ciphertext = encrypt_credential(request, first_workspace, "openai", "sentinel-api-key")

    assert b"sentinel-api-key" not in ciphertext
    assert (
        decrypt_credential(request, first_workspace, "openai", nonce, ciphertext)
        == "sentinel-api-key"
    )
    with pytest.raises(CredentialConfigurationError):
        decrypt_credential(request, other_workspace, "openai", nonce, ciphertext)
    with pytest.raises(CredentialConfigurationError):
        decrypt_credential(request, first_workspace, "openai", nonce, ciphertext[:-1] + b"x")


@pytest.mark.parametrize("key", [None, "not-base64", base64.urlsafe_b64encode(b"short").decode()])
def test_credential_encryption_fails_closed_without_valid_key(key: str | None) -> None:
    with pytest.raises(CredentialConfigurationError):
        encrypt_credential(_request(key), uuid4(), "openai", "sentinel-api-key")
