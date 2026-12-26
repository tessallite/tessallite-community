"""System-log credential redaction stays independent of host environment values."""

from __future__ import annotations

import pytest

from shared.system_logs.redaction import redact


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("private_key", "private-key-material-123"),
        ("AWS_SECRET_ACCESS_KEY", "aws-secret-material-123"),
        ("client_secret", "client-secret-material-123"),
        ("session_token", "session-token-material-123"),
        ("cloud/private-key", "cloud-key-material-123"),
        ("cloud_private-key", "cloud-key-material-456"),
        ("AZURE_CLIENT_SECRET", "azure-secret-material-123"),
        ("GCP_SERVICE_ACCOUNT_KEY", "gcp-key-material-123"),
    ],
)
def test_named_cloud_credentials_are_redacted_without_environment_setup(
    field, value
):
    rendered = redact(f"{field}={value}")

    assert value not in rendered
    assert rendered == f"{field}=[REDACTED]"


def test_pem_private_key_block_is_redacted_across_lines():
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    end = "-----END " + "PRIVATE KEY-----"
    body = "MII-fake-private-key-material"

    rendered = redact(f"startup key={begin}\n{body}\n{end}")

    assert rendered == "startup key=[REDACTED_PRIVATE_KEY]"
    assert body not in rendered
    assert begin not in rendered
    assert end not in rendered


@pytest.mark.parametrize("header", ["Cookie:", "set-cookie:", "COOKIE="])
def test_cookie_header_is_redacted_through_last_value(header):
    message = f"{header} session=first; tracking=second; third=last\nrequest failed"
    assert redact(message) == f"{header} [REDACTED]\nrequest failed"


@pytest.mark.parametrize("token", [
    "eyJhbGciOiJub25lIn0.e30.signature",
    "tesspat_" + "a" * 12 + "_example",
    "A1b_" * 10,
    "a" * 40,
    "tesspat_long_lowercase_credential_material",
])
def test_bare_tokens_are_removed_without_losing_request_identity(token):
    request_id = "12345678-1234-1234-1234-123456789abc"
    location = 'File "/app/services/model-service/src/api/system_settings.py", line 172, in put_setting'
    diagnostic = f"{location}\n{request_id} load_model_snapshot_for_deployed_version rejected"
    assert redact(f"{diagnostic} {token}") == f"{diagnostic} [REDACTED]"
    assert token not in redact(f'File "/app/{token}.py", line 172, in put_setting')
