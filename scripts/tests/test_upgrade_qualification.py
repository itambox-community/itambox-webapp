"""Policy tests for the automated multi-version upgrade qualification."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from scripts.qualification.upgrade_qualification import canary_spec
from scripts.qualification.upgrade_qualification.fixture_manifest import (
    FixtureManifestError,
    load_manifest,
    verify_fixture_files,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPOSITORY_ROOT / "scripts" / "qualification" / "fixtures"
CI_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "release.yml"
RUNNER = REPOSITORY_ROOT / "scripts" / "qualification" / "migrations" / "run-supported-upgrade.sh"
CONTAINER_RUNNER = REPOSITORY_ROOT / "scripts" / "qualification" / "migrations" / "run-container-upgrade.sh"
REQUIRED_ANCHORS = ("v1.0.0", "v1.0.2", "v1.2.0", "v1.3.1")


class FixtureManifestTests(unittest.TestCase):
    def test_checked_in_fixtures_match_the_pinned_manifest(self):
        manifest = load_manifest(FIXTURE_DIR)
        verified = verify_fixture_files(FIXTURE_DIR, manifest)

        self.assertEqual([entry["release"] for entry in verified], list(REQUIRED_ANCHORS))
        for entry in verified:
            self.assertTrue(entry["file"].endswith(".sql.gz"))
            self.assertEqual(len(entry["sha256"]), 64)
            self.assertGreater(entry["bytes"], 0)
            self.assertIn("@sha256:", entry["source_image"])

    def test_anchor_generations_are_known_release_states(self):
        manifest = load_manifest(FIXTURE_DIR)
        baseline = json.loads(
            (REPOSITORY_ROOT / "itambox" / "core" / "migration_baseline_manifest.json").read_text(encoding="utf-8")
        )
        generations = {state["generation"] for state in baseline["known_release_states"]}

        self.assertEqual(baseline["schema_version"], 2)
        for entry in manifest["anchors"]:
            self.assertSubset({entry["generation"]}, generations)

    def assertSubset(self, subset, superset):  # noqa: N802 - tiny alias keeps assertions readable
        self.assertTrue(subset <= superset, f"{subset} is not a subset of {superset}")

    def test_fixtures_are_sanitized_and_contain_no_plaintext_canaries(self):
        plaintexts = (
            canary_spec.LICENSE_PLAINTEXT,
            canary_spec.SMTP_PLAINTEXT,
            canary_spec.WEBHOOK_PLAINTEXT,
            canary_spec.API_CREDENTIAL_PLAINTEXT,
            canary_spec.LOGIN_PLAINTEXT,
            canary_spec.MEDIA_CONTENT.decode("utf-8").strip(),
        )
        for path in sorted(FIXTURE_DIR.glob("*.sql.gz")):
            data = gzip.decompress(path.read_bytes()).decode("utf-8", "replace")
            with self.subTest(fixture=path.name):
                for plaintext in plaintexts:
                    self.assertNotIn(plaintext, data)
                for ciphertext in (
                    canary_spec.LICENSE_CIPHERTEXT,
                    canary_spec.SMTP_CIPHERTEXT,
                    canary_spec.WEBHOOK_CIPHERTEXT,
                ):
                    self.assertIn(ciphertext, data)
                self.assertIn(canary_spec.TENANT_SLUG, data)
                self.assertIn(canary_spec.API_CREDENTIAL_PLAINTEXT[:8], data)

    def test_fixtures_are_restorable_on_postgresql_16(self):
        for path in sorted(FIXTURE_DIR.glob("*.sql.gz")):
            data = gzip.decompress(path.read_bytes())
            with self.subTest(fixture=path.name):
                self.assertNotIn(b"SET transaction_timeout", data)
                self.assertNotIn(b"\\restrict ", data)
                self.assertNotIn(b"\\unrestrict ", data)

    def test_tampered_fixture_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload = b"synthetic fixture payload\n"
            (root / "v1.0.0.sql.gz").write_bytes(payload)
            manifest = {
                "schema_version": 1,
                "required_anchors": ["v1.0.0"],
                "anchors": [
                    {
                        "release": "v1.0.0",
                        "tag": "v1.0.0",
                        "revision": "a" * 40,
                        "generation": "1.0.0",
                        "file": "v1.0.0.sql.gz",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "bytes": len(payload),
                        "source_image": "ghcr.io/itambox-community/itambox-webapp:1.0.0@sha256:" + "b" * 64,
                    }
                ],
            }
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (root / "v1.0.0.sql.gz").write_bytes(b"tamper!")
            loaded = load_manifest(root)
            with self.assertRaises(FixtureManifestError):
                verify_fixture_files(root, loaded)

    def test_missing_required_anchor_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manifest = {
                "schema_version": 1,
                "required_anchors": ["v1.0.0"],
                "anchors": [],
            }
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(FixtureManifestError):
                load_manifest(root)


class UpgradeQualificationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.ci = CI_WORKFLOW.read_text(encoding="utf-8")
        self.release = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        self.fixtures = load_manifest(FIXTURE_DIR)

    def _job_block(self, text: str, name: str) -> str:
        match = re.search(rf"(?m)^  {re.escape(name)}:\s*$", text)
        self.assertIsNotNone(match, f"workflow has no job {name!r}")
        following = re.search(r"(?m)^  [a-z0-9_-]+:\s*$", text[match.end() :])
        end = match.end() + following.start() if following else len(text)
        return text[match.start() : end]

    def test_ci_has_path_scoped_upgrade_qualification_job(self):
        job = self._job_block(self.ci, "upgrade-qualification")

        self.assertIn("name: Upgrade qualification", job)
        self.assertIn("scripts/qualification/migrations/run-supported-upgrade.sh", job)
        self.assertIn('ITAMBOX_QUALIFICATION_ANCHORS: "v1.0.0 v1.0.2 v1.2.0 v1.3.1"', job)
        self.assertIn("postgres:18@sha256:", job)
        self.assertIn("postgres:16@sha256:", job)
        self.assertIn("push to main: upgrade qualification always runs", job)
        self.assertIn("workflow_dispatch", job)
        self.assertIn("scripts/qualification/", job)
        self.assertIn("itambox/core/migration_preflight\\.py", job)
        self.assertIn("itambox/core/startup\\.py", job)
        self.assertIn("docker/entrypoint\\.sh", job)
        self.assertIn('ITAMBOX_QUALIFICATION_ANCHORS: "v1.0.0"', job)

    def test_release_workflow_blocks_prepare_release_on_both_qualification_jobs(self):
        prepare = self._job_block(self.release, "prepare-release")
        matrix = self._job_block(self.release, "upgrade-qualification")
        container = self._job_block(self.release, "upgrade-qualification-container")

        for job_name in ("upgrade-qualification", "upgrade-qualification-container"):
            self.assertIn(f"- {job_name}", prepare)
            self.assertIn(f"needs.{job_name}.result == 'success'", prepare)
        self.assertIn('ITAMBOX_QUALIFICATION_ANCHORS: "v1.0.0 v1.0.2 v1.2.0 v1.3.1"', matrix)
        self.assertIn('ITAMBOX_QUALIFICATION_ANCHORS: "v1.0.0"', matrix)
        self.assertIn("postgres:16@sha256:", matrix)
        self.assertIn("run-container-upgrade.sh", container)
        v131 = next(entry for entry in self.fixtures["anchors"] if entry["release"] == "v1.3.1")
        self.assertEqual(v131["generation"], "1.2.0")
        self.assertIn(v131["source_image"], container)
        self.assertIn("postgres:18@sha256:", container)

    def test_runner_covers_every_required_invariant(self):
        runner = RUNNER.read_text(encoding="utf-8")

        for required in (
            "migration_baseline_preflight --format=json",
            "startup_migrate --mode=apply",
            "schema is current; skipping migrate",
            "migration_baseline_preflight --mode=postflight --format=json",
            "check --deploy",
            "makemigrations --check --dry-run",
            "capture_schema_evidence",
            "compare_schema_evidence.py",
            "capture_recovery_evidence",
            "verify_recovery_evidence.py",
            "runtime_smoke",
            "qcluster",
            "unsupported-pre-1-0-state",
            "interrupted-or-unreleased-state",
            "recorder-missing-on-populated-db",
            "ITAMBOX_AUTO_MIGRATE=False",
            "UPGRADE_QUALIFICATION_PASS",
            'evidence="$(cd "$evidence" && pwd)"',
        ):
            with self.subTest(required=required):
                self.assertIn(required, runner)

    def test_container_runner_exercises_auto_migrate_entrypoint_and_idempotent_migrate(self):
        script = CONTAINER_RUNNER.read_text(encoding="utf-8")

        for required in (
            "ITAMBOX_AUTO_MIGRATE=True",
            "ITAMBOX_ENV=prod",
            "ITAMBOX_SECURE_SSL_REDIRECT=False",
            "upgrade-ready from schema generation",
            "schema is current; skipping migrate",
            "--mode=postflight --format=json",
            "CONTAINER_UPGRADE_PASS",
            "pg_isready",
            "ON_ERROR_STOP=1",
        ):
            with self.subTest(required=required):
                self.assertIn(required, script)


if __name__ == "__main__":
    unittest.main()
