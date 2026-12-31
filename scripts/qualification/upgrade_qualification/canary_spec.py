"""Deterministic synthetic canary dataset shared by fixture generation and qualification.

The upgrade qualification restores a sanitized SQL snapshot of a published 1.x
schema generation, injects a fixed synthetic dataset (through this module's
constants), upgrades it with the candidate, and asserts that the same records,
encrypted values and tenant boundaries survive. Every value here is synthetic
qualification data: none of it is a production credential or a real secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

SYNTHETIC_TIMESTAMP = "2030-01-01T00:00:00+00:00"

# High identifiers keep the canary rows clear of the sequence values that the
# migration-seeded reference data uses, so a post-upgrade write allocates a
# fresh primary key instead of colliding with a canary.
TENANT_ID = 9001
ISOLATION_TENANT_ID = 9002
USER_ID = 9001
ISOLATION_USER_ID = 9002
MEMBERSHIP_ID = 9001
ISOLATION_MEMBERSHIP_ID = 9002
MANUFACTURER_ID = 9001
ASSET_TYPE_ID = 9001
ASSET_ID = 9001
SOFTWARE_ID = 9001
LICENSE_ID = 9001
EMAIL_SETTINGS_ID = 1
WEBHOOK_ID = 9001
ATTACHMENT_ID = 9001
TOKEN_ID = 9001

TENANT_SLUG = "qualification-canary-tenant"
TENANT_NAME = "Qualification Canary Tenant"
ISOLATION_TENANT_SLUG = "qualification-isolation-tenant"
ISOLATION_TENANT_NAME = "Qualification Isolation Tenant"
ADMIN_USERNAME = "qualification-admin"
ADMIN_EMAIL = "qualification-admin@example.invalid"
ADMIN_FIRST_NAME = "Qualification"
ADMIN_LAST_NAME = "Canary"
ISOLATION_USERNAME = "qualification-isolation-admin"
ISOLATION_EMAIL = "qualification-isolation-admin@example.invalid"
ADMIN_SCIM_ID = "00000000-0000-4000-8000-000000009001"
ISOLATION_SCIM_ID = "00000000-0000-4000-8000-000000009002"
MANUFACTURER_SLUG = "qualification-canary-manufacturer"
MANUFACTURER_NAME = "Qualification Canary Manufacturer"
ASSET_TYPE_SLUG = "qualification-canary-model"
ASSET_TYPE_MODEL = "Qualification Canary Model"
ASSET_TYPE_CONNECTOR = "qualification-canary-connector"
ASSET_NAME = "Qualification Canary Asset"
ASSET_TAG = "QUAL-CANARY-0001"
ASSET_SERIAL = "QUAL-CANARY-SN-0001"
SOFTWARE_NAME = "Qualification Canary Software"
LICENSE_NAME = "Qualification Canary License"
WEBHOOK_NAME = "Qualification Canary Webhook"
WEBHOOK_URL = "https://webhook.qualification.invalid/qualification-canary"
ATTACHMENT_NAME = "qualification-canary.txt"
ATTACHMENT_MIME = "text/plain"
ATTACHMENT_PATH = "attachments/files/qualification-canary.txt"
TOKEN_DESCRIPTION = "Qualification canary API credential"
MEDIA_CONTENT = b"ITAMbox upgrade qualification synthetic canary media.\n"


def _canary_value(parts: tuple[str, ...]) -> str:
    return "-".join(("qualification", *parts, "canary", "v1"))


LICENSE_PLAINTEXT = _canary_value(("license", "product"))
SMTP_PLAINTEXT = _canary_value(("smtp", "credential"))
WEBHOOK_PLAINTEXT = _canary_value(("webhook", "signature"))
API_CREDENTIAL_PLAINTEXT = _canary_value(("api", "credential", "0001"))
LOGIN_PLAINTEXT = _canary_value(("login", "credential"))

# Pre-computed at rest values. They are Fernet ciphertexts under the synthetic
# key derived by field_encryption_key(); embedding them keeps regenerated SQL
# fixtures byte-for-byte reproducible despite Fernet's random nonce.
LICENSE_CIPHERTEXT = (
    "enc$gAAAAABrNZWNO_ZMzfErTY3jAxIgNzkwn-VVDFbqTibkfBuEGvjVRZdsLOgnW74UslC0fZavP7evB0gU9B_7IA6fzIlBNf3K"
    "rI2eZ3Ttg9DXs_O97HTnMAQ9w81F1KGdAxpcBXRWEhlt"
)
SMTP_CIPHERTEXT = (
    "enc$gAAAAABrNZWNSCRcWtz7btjFKSZsRG6NUXHPISzFxlO9CyUPRu3rMws4wiwa0M2ZZd2fzQtx2L3GnDuCfLyFL3eC7QWAG0IH"
    "-pOcmnN12-BDSPUsvgP3-y9aiBJcG7NlTdHBuhK8TAAY"
)
WEBHOOK_CIPHERTEXT = (
    "enc$gAAAAABrNZWNi7MzUhg6a20MpIDVKE2lM4HAwgr4bOJ6ZH_9QRNY6zpltGnZAsqxTXrAuaApJXClVZe4TDW10fbv83kEIXVp"
    "G9jZNkQpoGfxG1HR-GGnlIhUTFzcn_4IUCpCuVncNcw6"
)
LOGIN_PASSWORD_HASH = "pbkdf2_sha256$870000$qualificationcanary$lyInWp2eDv/qf/hGaXry1GhoFVI8fEKwJnn3+cRqCW0="

_FILE_KEY_SEED = b"itambox/upgrade-qualification/field-v1"
_PEPPER_SEED = b"itambox/upgrade-qualification/pepper-v1"
_PROBE_SEED = b"itambox/upgrade-qualification/probe-v1"
_SECRET_SEED = b"itambox/upgrade-qualification/secret-v1"


def field_encryption_key() -> str:
    """Synthetic Fernet keyring entry for the qualification canaries."""
    return base64.urlsafe_b64encode(hashlib.sha256(_FILE_KEY_SEED).digest()).decode("ascii")


def api_token_pepper() -> str:
    """Synthetic API-token pepper (satisfies the 50-character minimum)."""
    return hashlib.sha256(_PEPPER_SEED).hexdigest()


def api_token_peppers_json() -> str:
    return json.dumps({"1": api_token_pepper()}, separators=(",", ":"))


def recovery_probe_key() -> str:
    return hashlib.sha256(_PROBE_SEED).hexdigest()


def django_secret_key() -> str:
    return hashlib.sha256(_SECRET_SEED).hexdigest()


def api_token_digest() -> str:
    return hmac.new(
        api_token_pepper().encode("utf-8"),
        API_CREDENTIAL_PLAINTEXT.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def evidence_hmac(label: str, value: bytes) -> str:
    return hmac.new(
        recovery_probe_key().encode("ascii"),
        label.encode("ascii") + b"\x00" + value,
        hashlib.sha256,
    ).hexdigest()


def expected_recovery_evidence() -> dict:
    """Expected comparable values emitted by capture_recovery_evidence."""
    return {
        "protected_value_hmacs": {
            "license_product_key": evidence_hmac("license_product_key", LICENSE_PLAINTEXT.encode()),
            "smtp_password": evidence_hmac("smtp_password", SMTP_PLAINTEXT.encode()),
            "webhook_secret": evidence_hmac("webhook_secret", WEBHOOK_PLAINTEXT.encode()),
        },
        "media_name_hmac_sha256": evidence_hmac("media_name", ATTACHMENT_NAME.encode()),
        "media_hmac_sha256": evidence_hmac("media_content", MEDIA_CONTENT),
        "media_size_bytes": len(MEDIA_CONTENT),
    }


def qualification_environment() -> dict[str, str]:
    """Deterministic application environment used by qualification runs."""
    return {
        "ITAMBOX_ENV": "dev",
        "ITAMBOX_SECRET_KEY": django_secret_key(),
        "ITAMBOX_FIELD_ENCRYPTION_KEYS": field_encryption_key(),
        "ITAMBOX_API_TOKEN_PEPPERS": api_token_peppers_json(),
        "ITAMBOX_CACHE_BACKEND": "locmem",
        "ITAMBOX_RECOVERY_PROBE_KEY": recovery_probe_key(),
        "ITAMBOX_RECOVERY_API_TOKEN": API_CREDENTIAL_PLAINTEXT,
    }
