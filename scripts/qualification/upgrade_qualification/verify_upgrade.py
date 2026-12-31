"""Verify data, crypto, tenant isolation, guards and writes after an upgrade.

Runs inside the candidate checkout against the upgraded database. The canary
values come from the shared synthetic canary specification.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canary_spec as spec  # noqa: E402
from django.db import DatabaseError, connection, transaction  # noqa: E402

from assets.models import Asset, AssetType, Manufacturer  # noqa: E402
from core.models import EmailSettings  # noqa: E402
from extras.models import CustomField, CustomFieldChoiceSet, FileAttachment, WebhookEndpoint  # noqa: E402
from licenses.models import License  # noqa: E402
from organization.access import accessible_tenant_ids  # noqa: E402
from organization.models import Membership, Tenant  # noqa: E402
from software.models import Software  # noqa: E402
from users.models import Token, User  # noqa: E402

result = {}

# Tenant canaries and membership survive.
tenant = Tenant._base_manager.get(pk=spec.TENANT_ID)
isolation_tenant = Tenant._base_manager.get(pk=spec.ISOLATION_TENANT_ID)
assert tenant.slug == spec.TENANT_SLUG and tenant.name == spec.TENANT_NAME
assert isolation_tenant.slug == spec.ISOLATION_TENANT_SLUG
membership = Membership._base_manager.get(pk=spec.MEMBERSHIP_ID)
assert membership.user_id == spec.USER_ID and membership.tenant_id == spec.TENANT_ID and membership.is_active
admin = User._base_manager.get(pk=spec.USER_ID)
assert admin.username == spec.ADMIN_USERNAME and admin.is_superuser and admin.is_active and admin.can_login
isolation_admin = User._base_manager.get(pk=spec.ISOLATION_USER_ID)
assert isolation_admin.username == spec.ISOLATION_USERNAME and not isolation_admin.is_superuser

# Asset catalogue and record canaries survive with their custom field data.
manufacturer = Manufacturer._base_manager.get(pk=spec.MANUFACTURER_ID)
assert manufacturer.slug == spec.MANUFACTURER_SLUG
asset_type = AssetType._base_manager.get(pk=spec.ASSET_TYPE_ID)
expected_type_data = {"memory_capacity": "16.000", "storage_capacity": "512.000"}
assert asset_type.custom_field_data == expected_type_data, asset_type.custom_field_data
assert asset_type.slug == spec.ASSET_TYPE_SLUG and asset_type.model == spec.ASSET_TYPE_MODEL
result["asset_type_custom_field_data"] = asset_type.custom_field_data

asset = Asset._base_manager.get(pk=spec.ASSET_ID)
expected_asset_data = {"hostname": "canary-host", "firmware_version": "1.0.0"}
assert asset.custom_field_data == expected_asset_data, asset.custom_field_data
assert asset.name == spec.ASSET_NAME and asset.asset_tag == spec.ASSET_TAG
assert asset.serial_number == spec.ASSET_SERIAL and asset.tenant_id == spec.TENANT_ID
assert asset.asset_type_id == spec.ASSET_TYPE_ID
result["asset_custom_field_data"] = asset.custom_field_data

# Tenant isolation: the tenant rows are disjoint and the non-superuser in the
# isolation tenant cannot reach the canary tenant.
tenant_assets = Asset._base_manager.filter(tenant_id=spec.TENANT_ID)
assert list(tenant_assets.values_list("pk", flat=True)) == [spec.ASSET_ID]
assert not Asset._base_manager.filter(tenant_id=spec.ISOLATION_TENANT_ID).exists()
assert not Asset._base_manager.filter(tenant__isnull=True, name=spec.ASSET_NAME).exists()
assert accessible_tenant_ids(isolation_admin) == {spec.ISOLATION_TENANT_ID}
assert spec.TENANT_ID not in accessible_tenant_ids(isolation_admin)
result["tenant_isolation"] = "ok"

# Encrypted canaries decrypt with the configured keyring (ciphertext at rest).
license_obj = License._base_manager.get(pk=spec.LICENSE_ID)
assert license_obj.tenant_id == spec.TENANT_ID and license_obj.software_id == spec.SOFTWARE_ID
assert license_obj.product_key.startswith("enc$")
assert license_obj.decrypted_product_key == spec.LICENSE_PLAINTEXT
software = Software._base_manager.get(pk=spec.SOFTWARE_ID)
assert software.name == spec.SOFTWARE_NAME and software.tenant_id == spec.TENANT_ID

email = EmailSettings._base_manager.get(pk=spec.EMAIL_SETTINGS_ID)
assert email.smtp_password.startswith("enc$")
assert email.smtp_password_decrypted == spec.SMTP_PLAINTEXT

webhook = WebhookEndpoint._base_manager.get(pk=spec.WEBHOOK_ID)
assert webhook.tenant_id == spec.TENANT_ID and webhook.url == spec.WEBHOOK_URL
assert webhook.secret.startswith("enc$")
assert webhook.secret_decrypted == spec.WEBHOOK_PLAINTEXT
result["encrypted_fields"] = "ok"

# API token: the digest matches the synthetic plaintext and resolves to the
# canary user/tenant; an unrelated plaintext resolves to nothing.
token = Token.find_by_key(spec.API_CREDENTIAL_PLAINTEXT)
assert token is not None, "canary API token digest did not resolve"
assert token.pk == spec.TOKEN_ID and token.tenant_id == spec.TENANT_ID and token.user_id == spec.USER_ID
assert not token.is_expired
assert Token.find_by_key("not-the-canary-credential") is None
result["api_token"] = "ok"

attachment = FileAttachment._base_manager.get(pk=spec.ATTACHMENT_ID)
assert attachment.name == spec.ATTACHMENT_NAME and attachment.mime_type == spec.ATTACHMENT_MIME
assert attachment.object_id == spec.ASSET_ID and attachment.content_object == asset
result["attachment"] = "ok"

# Application-level write after the upgrade.
with transaction.atomic():
    asset_type.custom_field_data = {**asset_type.custom_field_data, "memory_capacity": "32.000"}
    asset_type.save(update_fields=["custom_field_data"])
asset_type.refresh_from_db()
assert asset_type.custom_field_data["memory_capacity"] == "32.000"
result["post_upgrade_write"] = asset_type.custom_field_data["memory_capacity"]

with transaction.atomic():
    created = Asset._base_manager.create(
        name="Qualification Post-Upgrade Write Asset",
        asset_type=asset_type,
        tenant=tenant,
        currency="EUR",
        custom_field_data={},
    )
    assert created.pk is not None and created.pk != spec.ASSET_ID
    created.delete()
result["post_upgrade_insert"] = "ok"

# The shipped core vocabulary and PostgreSQL identity guards survive.
result["core_fields"] = CustomField.objects.filter(namespace="itambox", management_kind="core").count()
result["core_choice_sets"] = CustomFieldChoiceSet.objects.filter(namespace="itambox", management_kind="core").count()
assert result["core_fields"] and result["core_choice_sets"]

with connection.cursor() as cursor:
    try:
        cursor.execute("UPDATE extras_customfield SET name = 'renamed' WHERE namespace = 'itambox'")
        raise AssertionError("definition identity update unexpectedly succeeded")
    except DatabaseError as exc:
        assert "immutable" in str(exc), exc
with connection.cursor() as cursor:
    try:
        cursor.execute(
            "UPDATE assets_assettype SET connector_identity = 'qualification-changed' WHERE id = %s",
            [spec.ASSET_TYPE_ID],
        )
        raise AssertionError("asset type connector identity update unexpectedly succeeded")
    except DatabaseError as exc:
        assert "immutable" in str(exc), exc
result["identity_guards"] = "ok"

print("VERIFY " + json.dumps(result, sort_keys=True))
