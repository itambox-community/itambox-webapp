#!/usr/bin/env python3
"""Compare capture_recovery_evidence output with the deterministic canary expectations."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canary_spec as spec  # noqa: E402


def _media_failures(media: dict, expected: dict) -> list[str]:
    failures = []
    checks = (
        ("hmac_sha256", expected["media_hmac_sha256"], "media content hmac does not match the canary media"),
        ("name_hmac_sha256", expected["media_name_hmac_sha256"], "media name hmac does not match the canary media"),
        ("size_bytes", expected["media_size_bytes"], "media size does not match the canary media"),
    )
    for field, expected_value, message in checks:
        if media.get(field) != expected_value:
            failures.append(message)
    return failures


def _plaintext_leaks(serialized: str) -> list[str]:
    plaintexts = (
        ("license", spec.LICENSE_PLAINTEXT),
        ("smtp", spec.SMTP_PLAINTEXT),
        ("webhook", spec.WEBHOOK_PLAINTEXT),
        ("api credential", spec.API_CREDENTIAL_PLAINTEXT),
        ("media", spec.MEDIA_CONTENT.decode("utf-8").strip()),
    )
    return [f"{label} plaintext leaked into recovery evidence" for label, value in plaintexts if value in serialized]


def _collect_failures(evidence: dict) -> list[str]:
    expected = spec.expected_recovery_evidence()
    failures = []
    if evidence.get("schema_version") != 1:
        failures.append(f"unexpected evidence schema_version {evidence.get('schema_version')!r}")
    if evidence.get("api_token_verified") is not True:
        failures.append("api_token_verified is not true")
    expected_ciphertext = {"license_product_key": True, "smtp_password": True, "webhook_secret": True}
    if evidence.get("ciphertext_at_rest") != expected_ciphertext:
        failures.append(f"unexpected ciphertext_at_rest: {evidence.get('ciphertext_at_rest')!r}")
    if evidence.get("protected_value_hmacs") != expected["protected_value_hmacs"]:
        failures.append("protected_value_hmacs do not match the synthetic canary plaintexts")
    failures.extend(_media_failures(evidence.get("media") or {}, expected))
    counts = evidence.get("counts") or {}
    for key in ("attachments", "email_settings", "licenses", "webhooks"):
        if counts.get(key) != 1:
            failures.append(f"counts[{key!r}]={counts.get(key)!r} expected 1")
    failures.extend(_plaintext_leaks(json.dumps(evidence)))
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    args = parser.parse_args()
    try:
        evidence = json.loads(args.payload.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"RECOVERY_EVIDENCE_INVALID: {exc}", file=sys.stderr)
        return 1
    failures = _collect_failures(evidence)
    if failures:
        print("RECOVERY_EVIDENCE_ASSERTION_FAILED: " + "; ".join(failures), file=sys.stderr)
        return 1
    print("RECOVERY_EVIDENCE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
