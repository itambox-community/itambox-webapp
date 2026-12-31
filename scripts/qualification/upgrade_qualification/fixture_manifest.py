#!/usr/bin/env python3
"""Load, validate and verify the checked-in upgrade fixture manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ANCHOR_FIELDS = ("release", "tag", "revision", "generation", "file", "sha256", "bytes")


class FixtureManifestError(ValueError):
    """Raised when the upgrade fixture manifest or its files are invalid."""


def default_fixture_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "fixtures"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_header(manifest: dict) -> list[str]:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise FixtureManifestError("upgrade fixture manifest must declare schema_version 1")
    anchors = manifest.get("anchors")
    if not isinstance(anchors, list) or not anchors:
        raise FixtureManifestError("upgrade fixture manifest must list at least one anchor")
    required = manifest.get("required_anchors")
    if not isinstance(required, list) or not required or any(not isinstance(item, str) for item in required):
        raise FixtureManifestError("upgrade fixture manifest must declare required_anchors")
    return required


def _validate_source_image(entry: dict, release: str) -> None:
    source_image = entry.get("source_image")
    if source_image is None:
        return
    if not isinstance(source_image, str) or "@" not in source_image:
        raise FixtureManifestError(f"upgrade fixture manifest source_image for {release} is not digest-pinned")
    _, _, digest = source_image.partition("@")
    if _DIGEST_RE.fullmatch(digest) is None:
        raise FixtureManifestError(f"upgrade fixture manifest source_image digest for {release} is invalid")


def _validate_anchor(entry: dict, seen_releases: set[str]) -> None:
    if not isinstance(entry, dict):
        raise FixtureManifestError("upgrade fixture manifest anchors must be objects")
    missing = [field for field in _ANCHOR_FIELDS if field not in entry]
    if missing:
        raise FixtureManifestError(f"upgrade fixture manifest anchor is missing {', '.join(missing)}")
    release = entry["release"]
    if not isinstance(release, str) or not release.startswith("v") or release in seen_releases:
        raise FixtureManifestError(f"upgrade fixture manifest has an invalid or duplicate release {release!r}")
    if not isinstance(entry["tag"], str) or not entry["tag"].startswith("v"):
        raise FixtureManifestError(f"upgrade fixture manifest tag for {release} is invalid")
    revision = entry["revision"]
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise FixtureManifestError(f"upgrade fixture manifest revision for {release} is not a full Git SHA")
    if not isinstance(entry["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None:
        raise FixtureManifestError(f"upgrade fixture manifest sha256 for {release} is not a SHA-256 hex digest")
    if not isinstance(entry["bytes"], int) or entry["bytes"] <= 0:
        raise FixtureManifestError(f"upgrade fixture manifest byte size for {release} is invalid")
    if not isinstance(entry["file"], str) or Path(entry["file"]).name != entry["file"]:
        raise FixtureManifestError(f"upgrade fixture manifest file for {release} must be a plain filename")
    _validate_source_image(entry, release)
    seen_releases.add(release)


def load_manifest(fixture_dir: Path) -> dict:
    path = Path(fixture_dir) / MANIFEST_NAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FixtureManifestError(f"unable to read upgrade fixture manifest {path}: {exc}") from exc
    required = _validate_header(manifest)
    seen_releases: set[str] = set()
    for entry in manifest["anchors"]:
        _validate_anchor(entry, seen_releases)
    for release in required:
        if release not in seen_releases:
            raise FixtureManifestError(f"upgrade fixture manifest is missing required anchor {release}")
    return manifest


def anchor_for_release(manifest: dict, release: str) -> dict:
    for entry in manifest["anchors"]:
        if entry["release"] == release:
            return entry
    raise FixtureManifestError(f"upgrade fixture manifest has no anchor for {release}")


def verify_fixture_files(fixture_dir: Path, manifest: dict | None = None) -> list[dict]:
    fixture_dir = Path(fixture_dir)
    manifest = load_manifest(fixture_dir) if manifest is None else manifest
    verified = []
    for entry in manifest["anchors"]:
        path = fixture_dir / entry["file"]
        if not path.is_file():
            raise FixtureManifestError(f"upgrade fixture {entry['file']} is missing")
        actual_size = path.stat().st_size
        if actual_size != entry["bytes"]:
            raise FixtureManifestError(
                f"upgrade fixture {entry['file']} size {actual_size} does not match pinned {entry['bytes']}"
            )
        actual_sha = sha256_file(path)
        if actual_sha != entry["sha256"]:
            raise FixtureManifestError(
                f"upgrade fixture {entry['file']} sha256 {actual_sha} does not match pinned {entry['sha256']}"
            )
        verified.append(entry)
    return verified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "get"))
    parser.add_argument("release", nargs="?")
    parser.add_argument("field", nargs="?")
    parser.add_argument("--fixture-dir", type=Path, default=default_fixture_dir())
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.fixture_dir)
        if args.command == "get":
            if not args.release or not args.field:
                parser.error("get requires RELEASE and FIELD")
            print(anchor_for_release(manifest, args.release).get(args.field, ""))
            return 0
        entries = verify_fixture_files(args.fixture_dir, manifest)
    except FixtureManifestError as exc:
        print(f"FIXTURE_MANIFEST_INVALID: {exc}", file=sys.stderr)
        return 1
    for entry in entries:
        print(f"{entry['release']} generation={entry['generation']} sha256={entry['sha256']} bytes={entry['bytes']}")
    print(f"FIXTURE_MANIFEST_OK anchors={len(entries)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
