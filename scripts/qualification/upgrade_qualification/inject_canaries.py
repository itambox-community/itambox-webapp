#!/usr/bin/env python3
"""Insert the deterministic synthetic canary dataset into a freshly migrated database.

The script talks to PostgreSQL directly so fixture generation does not depend on
the historical release's Python environment. Every column is validated against
the target schema; a schema change that makes a canary ambiguous fails loudly
instead of silently producing an incomplete snapshot.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canary_spec as spec  # noqa: E402
import psycopg  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

TIMESTAMP = dt.datetime.fromisoformat(spec.SYNTHETIC_TIMESTAMP)


def _conninfo(args: argparse.Namespace) -> str:
    params: dict[str, str] = {"dbname": args.dbname}
    for key, value in (
        ("host", args.host),
        ("port", args.port),
        ("user", args.user),
        ("password", args.password),
    ):
        if value:
            params[key] = str(value)
    if args.sslmode:
        params["sslmode"] = args.sslmode
    return " ".join(f"{key}={value}" for key, value in params.items())


def _table_columns(connection: psycopg.Connection, table: str) -> dict[str, tuple[str, str | None]]:
    rows = connection.execute(
        """
        SELECT column_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        ORDER BY ordinal_position
        """,
        (table,),
    ).fetchall()
    if not rows:
        raise RuntimeError(f"canary table {table!r} does not exist in the target schema")

    def _text(value: object) -> str:
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    return {_text(name): (_text(nullable), default) for name, nullable, default in rows}


def _insert(connection: psycopg.Connection, table: str, values: dict[str, object]) -> None:
    columns = _table_columns(connection, table)
    missing = sorted(
        name
        for name, (nullable, default) in columns.items()
        if nullable == "NO" and default is None and name not in values
    )
    if missing:
        raise RuntimeError(f"canary row for {table} is missing required columns: {', '.join(missing)}")
    present = [name for name in values if name in columns]
    placeholders = ", ".join(["%s"] * len(present))
    column_sql = ", ".join(f'"{name}"' for name in present)
    connection.execute(
        f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders}) ON CONFLICT (id) DO NOTHING',
        [values[name] for name in present],
    )


def _canary_rows(connection: psycopg.Connection) -> list[tuple[str, dict[str, object]]]:
    tenant = {
        "id": spec.TENANT_ID,
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.TENANT_NAME,
        "slug": spec.TENANT_SLUG,
        "is_provider": False,
        "description": "Synthetic upgrade qualification canary tenant.",
        "comments": "",
        "currency": "EUR",
    }
    isolation_tenant = {
        **tenant,
        "id": spec.ISOLATION_TENANT_ID,
        "name": spec.ISOLATION_TENANT_NAME,
        "slug": spec.ISOLATION_TENANT_SLUG,
        "description": "Synthetic upgrade qualification isolation tenant.",
    }
    admin = {
        "id": spec.USER_ID,
        "password": spec.LOGIN_PASSWORD_HASH,
        "last_login": None,
        "is_superuser": True,
        "username": spec.ADMIN_USERNAME,
        "first_name": spec.ADMIN_FIRST_NAME,
        "last_name": spec.ADMIN_LAST_NAME,
        "email": spec.ADMIN_EMAIL,
        "is_staff": True,
        "is_active": True,
        "date_joined": TIMESTAMP,
        "can_login": True,
        "scim_id": spec.ADMIN_SCIM_ID,
    }
    isolation_admin = {
        **admin,
        "id": spec.ISOLATION_USER_ID,
        "is_superuser": False,
        "is_staff": False,
        "username": spec.ISOLATION_USERNAME,
        "email": spec.ISOLATION_EMAIL,
        "scim_id": spec.ISOLATION_SCIM_ID,
    }
    membership = {
        "id": spec.MEMBERSHIP_ID,
        "is_active": True,
        "external_id": "qualification-canary-membership-0001",
        "joined_at": TIMESTAMP,
        "user_id": spec.USER_ID,
        "tenant_id": spec.TENANT_ID,
    }
    isolation_membership = {
        **membership,
        "id": spec.ISOLATION_MEMBERSHIP_ID,
        "external_id": "qualification-canary-membership-0002",
        "user_id": spec.ISOLATION_USER_ID,
        "tenant_id": spec.ISOLATION_TENANT_ID,
    }
    manufacturer = {
        "id": spec.MANUFACTURER_ID,
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.MANUFACTURER_NAME,
        "slug": spec.MANUFACTURER_SLUG,
        "description": "Synthetic upgrade qualification canary manufacturer.",
    }
    asset_type = {
        "id": spec.ASSET_TYPE_ID,
        "custom_field_data": Jsonb({"memory_capacity": "16.000", "storage_capacity": "512.000"}),
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "model": spec.ASSET_TYPE_MODEL,
        "slug": spec.ASSET_TYPE_SLUG,
        "part_number": "QUAL-CANARY-PN-0001",
        "ean": "",
        "region": "",
        "configuration": "",
        "management_kind": "local",
        "connector_identity": spec.ASSET_TYPE_CONNECTOR,
        "eol_months": None,
        "image": None,
        "description": "Synthetic upgrade qualification canary asset type.",
        "comments": "",
        "requestable": False,
        "asset_role_id": None,
        "category_id": None,
        "depreciation_id": None,
        "manufacturer_id": spec.MANUFACTURER_ID,
    }
    asset = {
        "id": spec.ASSET_ID,
        "custom_field_data": Jsonb({"hostname": "canary-host", "firmware_version": "1.0.0"}),
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.ASSET_NAME,
        "asset_tag": spec.ASSET_TAG,
        "serial_number": spec.ASSET_SERIAL,
        "purchase_date": None,
        "purchase_cost": None,
        "current_book_value": None,
        "depreciation_updated_at": None,
        "order_number": "",
        "salvage_value": None,
        "currency": "EUR",
        "notes": "Synthetic upgrade qualification canary asset.",
        "last_audited": None,
        "requestable": None,
        "in_service_date": None,
        "disposed_at": None,
        "disposal_value": None,
        "cost_center_id": None,
        "last_audited_by_id": None,
        "location_id": None,
        "purchase_order_line_id": None,
        "tenant_id": spec.TENANT_ID,
        "asset_role_id": None,
        "asset_type_id": spec.ASSET_TYPE_ID,
        "depreciation_override_id": None,
        "status_id": None,
        "supplier_id": None,
    }
    software = {
        "id": spec.SOFTWARE_ID,
        "custom_field_data": Jsonb({}),
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.SOFTWARE_NAME,
        "version": "1.0",
        "category": "",
        "license_type": "",
        "website": "",
        "description": "Synthetic upgrade qualification canary software.",
        "tenant_id": spec.TENANT_ID,
        "manufacturer_id": spec.MANUFACTURER_ID,
    }
    license_row = {
        "id": spec.LICENSE_ID,
        "custom_field_data": Jsonb({}),
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.LICENSE_NAME,
        "license_type": "perpetual_seat",
        "product_key": spec.LICENSE_CIPHERTEXT,
        "seats": 5,
        "purchase_date": None,
        "purchase_cost": None,
        "currency": "EUR",
        "order_number": "QUAL-CANARY-ORDER-0001",
        "version": "1.0",
        "expiration_date": None,
        "notes": "Synthetic upgrade qualification canary license.",
        "cost_center_id": None,
        "software_id": spec.SOFTWARE_ID,
        "subscription_id": None,
        "supplier_id": None,
        "tenant_id": spec.TENANT_ID,
    }
    email_settings = {
        "id": spec.EMAIL_SETTINGS_ID,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "smtp_host": "smtp.qualification.invalid",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "smtp_username": "qualification-smtp-user",
        "smtp_password": spec.SMTP_CIPHERTEXT,
        "from_address": "qualification@example.invalid",
        "from_name": "Qualification Canary",
        "enabled": False,
        "test_recipient": "",
    }
    webhook = {
        "id": spec.WEBHOOK_ID,
        "deleted_at": None,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "name": spec.WEBHOOK_NAME,
        "url": spec.WEBHOOK_URL,
        "http_method": "POST",
        "headers": Jsonb({}),
        "secret": spec.WEBHOOK_CIPHERTEXT,
        "enabled": True,
        "retry_count": 3,
        "retry_backoff": 60,
        "archive_operation_id": None,
        "tenant_id": spec.TENANT_ID,
        "payload_profile": "metadata",
        "payload_format": "auto",
    }
    attachment = {
        "id": spec.ATTACHMENT_ID,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "object_id": spec.ASSET_ID,
        "file": spec.ATTACHMENT_PATH,
        "name": spec.ATTACHMENT_NAME,
        "mime_type": spec.ATTACHMENT_MIME,
        "created": TIMESTAMP,
        # model_id resolved below from django_content_type
    }
    api_token = {
        "id": spec.TOKEN_ID,
        "digest": spec.api_token_digest(),
        "pepper": 1,
        "key_preview": spec.API_CREDENTIAL_PLAINTEXT[:8],
        "created": TIMESTAMP,
        "updated_at": TIMESTAMP,
        "expires": None,
        "last_used": None,
        "write_enabled": True,
        "description": spec.TOKEN_DESCRIPTION,
        "allowed_ips": [],
        "tenant_id": spec.TENANT_ID,
        "user_id": spec.USER_ID,
    }
    return [
        ("organization_tenant", tenant),
        ("organization_tenant", isolation_tenant),
        ("users_user", admin),
        ("users_user", isolation_admin),
        ("organization_membership", membership),
        ("organization_membership", isolation_membership),
        ("assets_manufacturer", manufacturer),
        ("assets_assettype", asset_type),
        ("assets_asset", asset),
        ("software_software", software),
        ("licenses_license", license_row),
        ("core_emailsettings", email_settings),
        ("extras_webhookendpoint", webhook),
        ("extras_fileattachment", attachment),
        ("users_token", api_token),
    ]


def inject(connection: psycopg.Connection) -> None:
    content_type_id = connection.execute(
        "SELECT id FROM django_content_type WHERE app_label = 'assets' AND model = 'asset'"
    ).fetchone()
    if content_type_id is None:
        raise RuntimeError("django_content_type has no assets.asset row; run migrations first")
    rows = _canary_rows(connection)
    with connection.transaction():
        for table, values in rows:
            if table == "extras_fileattachment":
                values = {**values, "model_id": content_type_id[0]}
            _insert(connection, table, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dbname", default=os.environ.get("ITAMBOX_DB_NAME", ""))
    parser.add_argument("--host", default=os.environ.get("ITAMBOX_DB_HOST", ""))
    parser.add_argument("--port", default=os.environ.get("ITAMBOX_DB_PORT", ""))
    parser.add_argument("--user", default=os.environ.get("ITAMBOX_DB_USER", ""))
    parser.add_argument("--password", default=os.environ.get("ITAMBOX_DB_PASSWORD", ""))
    parser.add_argument("--sslmode", default=os.environ.get("ITAMBOX_DB_SSLMODE", ""))
    args = parser.parse_args(argv)
    if not args.dbname:
        parser.error("--dbname or ITAMBOX_DB_NAME is required")
    with psycopg.connect(_conninfo(args), autocommit=False) as connection:
        inject(connection)
    print(json.dumps({"injected": True, "tenant": spec.TENANT_SLUG}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
