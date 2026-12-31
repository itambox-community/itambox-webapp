#!/usr/bin/env python3
"""Assert a migration_baseline_preflight JSON payload matches the qualification expectation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--state", required=True)
    parser.add_argument("--exit-code", type=int, required=True)
    parser.add_argument("--origin")
    parser.add_argument("--mode", default="upgrade")
    args = parser.parse_args()
    try:
        payload = json.loads(args.payload.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"PREFLIGHT_INVALID: unreadable preflight payload: {exc}", file=sys.stderr)
        return 1
    failures = []
    if payload.get("state") != args.state:
        failures.append(f"state={payload.get('state')!r} expected {args.state!r}")
    if payload.get("exit_code") != args.exit_code:
        failures.append(f"exit_code={payload.get('exit_code')!r} expected {args.exit_code!r}")
    if payload.get("mode") != args.mode:
        failures.append(f"mode={payload.get('mode')!r} expected {args.mode!r}")
    if args.origin is not None and payload.get("recognized_origin") != args.origin:
        failures.append(f"recognized_origin={payload.get('recognized_origin')!r} expected {args.origin!r}")
    if args.state == "upgrade-ready" and not payload.get("pending_ids"):
        failures.append("upgrade-ready payload has no pending_ids")
    if args.state == "current" and payload.get("pending_ids"):
        failures.append("current payload unexpectedly lists pending_ids")
    if failures:
        print("PREFLIGHT_ASSERTION_FAILED: " + "; ".join(failures), file=sys.stderr)
        return 1
    print(
        f"PREFLIGHT_OK state={payload['state']} exit={payload['exit_code']} "
        f"origin={payload.get('recognized_origin')} pending={len(payload.get('pending_ids', []))}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
