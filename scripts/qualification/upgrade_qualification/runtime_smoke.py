"""Runtime smoke checks executed inside the candidate checkout.

Verifies the HTTP surfaces an operator relies on after an upgrade: the health
endpoint, a real session login with the canary administrator, and the asset list
rendered for that session.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canary_spec as spec  # noqa: E402
from django.test import Client  # noqa: E402

client = Client()

health = client.get("/health/", HTTP_HOST="localhost", HTTP_X_FORWARDED_PROTO="https")
assert health.status_code == 200, health.status_code
health_payload = health.json()
assert health_payload["status"] == "ok", health_payload
assert health_payload["checks"]["database"] == "ok", health_payload

login_page = client.get("/accounts/login/", HTTP_HOST="localhost")
assert login_page.status_code == 200, login_page.status_code

login = client.post(
    "/accounts/login/",
    {"username": spec.ADMIN_USERNAME, "password": spec.LOGIN_PLAINTEXT},
    HTTP_HOST="localhost",
)
assert login.status_code == 302, (login.status_code, login.get("Location"))

asset_list = client.get("/assets/assets/", HTTP_HOST="localhost")
assert asset_list.status_code == 200, (asset_list.status_code, asset_list.get("Location"))
assert spec.ASSET_NAME.encode("utf-8") in asset_list.content

print(
    "RUNTIME_SMOKE "
    + json.dumps(
        {
            "health": health.status_code,
            "login": login.status_code,
            "asset_list": asset_list.status_code,
            "asset_list_contains_canary": True,
        },
        sort_keys=True,
    )
)
