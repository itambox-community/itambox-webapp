"""Regression tests for the canonical verification runner.

The runner is bash and most of its failure modes are shell semantics:
``set +e`` around the step subshell masks an early failure in a multi-command
step, a crashed secret scanner degrades to an empty report, the compose stack
drops ``GH_TOKEN``, the documented PG16 lane assumes a synchronized checkout,
differential coverage reads the wrong report and the Docker image label takes
the remote URL with any embedded credentials.

The execution tests build a throwaway git repository plus stub tools on PATH
and run the real ``scripts/canonical-verify.sh`` against it, so the assertions
cover what the runner actually records instead of the shape of the script.
They run on the bare Python 3.12 interpreter of the gates suite (Linux/bash).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER = REPO_ROOT / "scripts" / "canonical-verify.sh"
COMPOSE = REPO_ROOT / "docker-compose.verify.yml"
DEVCONTAINER = REPO_ROOT / ".devcontainer" / "devcontainer.json"
VERIFICATION = REPO_ROOT / "VERIFICATION.md"

FAKE_UV = r"""#!/usr/bin/env bash
set -euo pipefail
: "${STUB_LOG:?}"
printf 'uv %s\n' "$*" >>"$STUB_LOG"
case "${1:-}" in
  --version) echo "uv 0.14.0"; exit 0 ;;
  sync)
    if [ -n "${STUB_SYNC_MARKER:-}" ]; then : >"$STUB_SYNC_MARKER"; fi
    exit 0 ;;
esac
if [ "${1:-}" = "run" ] && [ -n "${STUB_SYNC_MARKER:-}" ] && [ ! -e "$STUB_SYNC_MARKER" ]; then
  echo "stub uv: dependencies are not synchronized" >&2
  exit 1
fi
if [ -n "${STUB_FAIL_SUBSTR:-}" ] && [[ " $* " == *" $STUB_FAIL_SUBSTR "* ]]; then
  echo "stub uv: injected failure for $STUB_FAIL_SUBSTR" >&2
  exit 7
fi
if [[ "$*" == *"import tomllib"* ]]; then echo "1.3.0"; exit 0; fi
if [[ "$*" == *"--collect-only"* ]]; then printf 'tests/test_sample.py::test_one\n'; exit 0; fi
if [[ "$*" == *"coverage combine"* ]]; then
  for arg in "$@"; do
    case "$arg" in
      --data-file=*) : >"${arg#--data-file=}" ;;
    esac
  done
  exit 0
fi
if [[ "$*" == *"coverage json"* ]]; then
  prev=""
  for arg in "$@"; do
    if [ "$prev" = "-o" ]; then printf '{"stub": true}\n' >"$arg"; fi
    prev="$arg"
  done
  exit 0
fi
if [[ "$*" == *"pytest"* ]]; then
  if [ -n "${COVERAGE_FILE:-}" ]; then printf 'stub-coverage-data\n' >"$COVERAGE_FILE"; fi
  for arg in "$@"; do
    case "$arg" in
      --cov-report=json:*) printf '{"stub": true}\n' >"${arg#--cov-report=json:}" ;;
    esac
  done
  exit 0
fi
exit 0
"""

FAKE_DOCKER = r"""#!/usr/bin/env bash
set -euo pipefail
: "${STUB_LOG:?}"
printf 'docker %s\n' "$*" >>"$STUB_LOG"
case "${1:-}" in
  info) exit 0 ;;
  *) exit 0 ;;
esac
"""

FAKE_XMLSEC = "#!/usr/bin/env bash\necho 'xmlsec1 1.2.3'\nexit 0\n"
FAKE_GH = "#!/usr/bin/env bash\nexit 1\n"

STUB_SECURITY_GATE = "import sys\n\nsys.exit(0)\n"

TRIVIAL_TEST = """import unittest


class StubTest(unittest.TestCase):
    def test_stub(self):
        self.assertTrue(True)
"""

INSTALL_TOOLS = r"""#!/usr/bin/env bash
set -euo pipefail
dir="$1"
mkdir -p "$dir"
cat > "$dir/trivy" <<'TRIVY'
#!/usr/bin/env bash
exit 0
TRIVY
cat > "$dir/gitleaks" <<'GITLEAKS'
#!/usr/bin/env bash
echo "gitleaks scanner crashed" >&2
exit 2
GITLEAKS
chmod +x "$dir/trivy" "$dir/gitleaks"
"""


def _write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("git") and sys.version_info[:2] == (3, 12),
    "the canonical runner execution tests need Linux, bash, git and Python 3.12",
)
class CanonicalVerifyRunnerExecutionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="canonical-verify-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.artifacts = self.tmp / "artifacts"
        self.bin = self.tmp / "bin"
        self.home = self.tmp / "home"
        self.log = self.tmp / "stub.log"
        for directory in (self.repo / "scripts" / "tests", self.repo / "itambox", self.bin, self.home):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.copy2(RUNNER, self.repo / "scripts" / "canonical-verify.sh")
        (self.repo / "scripts" / "canonical-verify.sh").chmod(0o755)
        _write(self.bin / "uv", FAKE_UV, 0o755)
        _write(self.bin / "docker", FAKE_DOCKER, 0o755)
        _write(self.bin / "xmlsec1", FAKE_XMLSEC, 0o755)
        _write(self.bin / "gh", FAKE_GH, 0o755)
        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith("ITAMBOX_") or key in {"GH_TOKEN", "PYTEST_WORKERS", "COVERAGE_FILE", "STUB_FAIL_SUBSTR"}:
                del self.env[key]
        self.env["PATH"] = f"{self.bin}:{self.env.get('PATH', '')}"
        self.env["HOME"] = str(self.home)
        self.env["PYTHON"] = sys.executable
        self.env["STUB_LOG"] = str(self.log)
        self.env["GIT_AUTHOR_NAME"] = "Hermes Test"
        self.env["GIT_AUTHOR_EMAIL"] = "hermes@example.invalid"
        self.env["GIT_COMMITTER_NAME"] = "Hermes Test"
        self.env["GIT_COMMITTER_EMAIL"] = "hermes@example.invalid"

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )

    def _commit(self) -> str:
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "synthetic checkout")
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def _run_runner(self, phases: str, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        run_env = self.env.copy()
        if env:
            run_env.update(env)
        return subprocess.run(
            [
                str(self.repo / "scripts" / "canonical-verify.sh"),
                "--repo",
                str(self.repo),
                "--artifacts",
                str(self.artifacts),
                "--phases",
                phases,
                *extra,
            ],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def _rows(self) -> dict[str, tuple[str, str]]:
        rows: dict[str, tuple[str, str]] = {}
        for line in (self.artifacts / "summary.tsv").read_text(encoding="utf-8").splitlines():
            status, name, _seconds, detail = line.split("\t")
            rows[name] = (status, detail)
        return rows

    def test_fail_fast_inside_multi_command_backend_step(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        self._commit()

        result = self._run_runner("backend", env={"STUB_FAIL_SUBSTR": "run --locked --no-sync python -"})

        rows = self._rows()
        status, detail = rows["backend: native runtime bindings"]
        self.assertEqual(status, "FAIL", "an early failure in a multi-command step must not be reported as PASS")
        self.assertEqual(result.returncode, 1)
        log_text = Path(detail).read_text(encoding="utf-8")
        self.assertIn("stub uv: injected failure", log_text)
        # The later command of the step (xmlsec1) succeeded, and the run continued.
        self.assertIn("backend: static typing policy gate", rows)

    def test_fail_fast_inside_multi_command_lint_step(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        self._commit()

        result = self._run_runner("lint", env={"STUB_FAIL_SUBSTR": "python scripts/check_localization_catalog.py"})

        rows = self._rows()
        status, detail = rows["lint: localization catalog and product language"]
        self.assertEqual(status, "FAIL")
        self.assertEqual(result.returncode, 1)
        self.assertIn("stub uv: injected failure", Path(detail).read_text(encoding="utf-8"))

    def test_gitleaks_scanner_failure_fails_the_history_step(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        _write(self.repo / "scripts" / "security_gate.py", STUB_SECURITY_GATE)
        _write(self.repo / "scripts" / "install_security_tools.sh", INSTALL_TOOLS, 0o755)
        _write(self.repo / "scripts" / "tests" / "__init__.py", "")
        _write(self.repo / "scripts" / "tests" / "test_security_gate.py", TRIVIAL_TEST)
        _write(self.repo / "scripts" / "tests" / "test_gitleaks_allowlist.py", TRIVIAL_TEST)
        for required in ("uv.lock", "itambox/package-lock.json", "itambox/tests/e2e/package-lock.json"):
            _write(self.repo / required, "")
        self._commit()

        result = self._run_runner("security")

        rows = self._rows()
        self.assertEqual(rows["security: policy validation and contract tests"][0], "PASS")
        self.assertEqual(rows["security: Gitleaks commit history scan"][0], "FAIL")
        self.assertEqual(result.returncode, 1)
        detail_log = Path(rows["security: Gitleaks commit history scan"][1]).read_text(encoding="utf-8")
        self.assertIn("Gitleaks history scan failed to complete", detail_log)
        report = self.artifacts / "security-tools" / "gitleaks.json"
        self.assertFalse(report.exists(), "a crashed scanner must not leave a synthetic empty report behind")

    def test_pg16_phase_syncs_dependencies_on_a_fresh_checkout(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        self._commit()
        marker = self.tmp / "uv-synced"
        self.assertFalse((self.repo / ".venv").exists())

        result = self._run_runner("pg16", env={"STUB_SYNC_MARKER": str(marker)})

        rows = self._rows()
        self.assertEqual(rows["pg16: uv sync --locked --group dev"][0], "PASS")
        self.assertEqual(rows["pg16: migrate and migration baseline preflight"][0], "PASS")
        self.assertEqual(rows["pg16: server version and btree_gist extension"][0], "PASS")
        self.assertEqual(rows["pg16: reservation overlap constraint suite"][0], "PASS")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(
            "no PostgreSQL 16 target configured", (self.artifacts / "summary.md").read_text(encoding="utf-8")
        )

    def test_differential_coverage_reads_combined_report_with_qualification(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        _write(self.repo / "scripts" / "qualification" / "placeholder.txt", "")
        self._commit()

        result = self._run_runner("backend,qualification", "--base-ref", "origin/main")

        rows = self._rows()
        self.assertEqual(rows["qualification: migration rehearsals"][0], "PASS")
        self.assertEqual(rows["backend: combined coverage report (lanes and qualification)"][0], "PASS")
        self.assertEqual(rows["backend: differential coverage vs origin/main"][0], "PASS")
        self.assertEqual(result.returncode, 0)
        self.assertTrue((self.artifacts / ".coverage.qualification").exists())
        self.assertTrue((self.artifacts / "coverage-combined.json").exists())
        log_text = self.log.read_text(encoding="utf-8")
        combine_lines = [line for line in log_text.splitlines() if ".coverage.gates" in line]
        self.assertTrue(combine_lines, "qualification coverage must be combined into the gates report")
        diff_lines = [line for line in log_text.splitlines() if "scripts/check_diff_coverage.py" in line]
        self.assertEqual(len(diff_lines), 1)
        self.assertIn(f"--coverage-json {self.artifacts / 'coverage-combined.json'}", diff_lines[0])

    def test_combined_report_falls_back_to_lane_report_without_qualification(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        self._commit()

        result = self._run_runner("backend", "--base-ref", "origin/main")

        rows = self._rows()
        self.assertEqual(rows["backend: combined coverage report (lanes and qualification)"][0], "PASS")
        self.assertEqual(rows["backend: differential coverage vs origin/main"][0], "PASS")
        self.assertEqual(result.returncode, 0)
        lanes = (self.artifacts / "coverage-lanes.json").read_text(encoding="utf-8")
        combined = (self.artifacts / "coverage-combined.json").read_text(encoding="utf-8")
        self.assertEqual(combined, lanes)
        log_text = self.log.read_text(encoding="utf-8")
        self.assertNotIn(".coverage.gates", log_text)
        diff_lines = [line for line in log_text.splitlines() if "scripts/check_diff_coverage.py" in line]
        self.assertEqual(len(diff_lines), 1)
        self.assertIn(f"--coverage-json {self.artifacts / 'coverage-combined.json'}", diff_lines[0])

    def test_docker_image_build_ignores_credentials_in_the_remote_url(self):
        _write(self.repo / "pyproject.toml", '[project]\nname = "itambox"\nversion = "1.3.0"\n')
        _write(self.repo / "scripts" / "docker-smoke-test.sh", "#!/usr/bin/env bash\nexit 0\n", 0o755)
        _write(self.repo / "scripts" / "tests" / "test_docker_smoke_helpers.sh", "#!/usr/bin/env bash\nexit 0\n", 0o755)
        _write(self.repo / ".github" / "workflows" / "docker-smoke.yml", "name: stub\n")
        _write(self.repo / "docker-compose.yml", "name: stub\nservices: {}\n")
        self._commit()
        self._git(
            "remote",
            "add",
            "origin",
            "https://ci-user:s3cr3t-token@github.invalid/itambox-community/itambox-webapp.git",
        )

        result = self._run_runner("docker")

        rows = self._rows()
        self.assertEqual(rows["docker: production image build"][0], "PASS")
        self.assertEqual(rows["docker: production compose smoke test"][0], "PASS")
        self.assertEqual(result.returncode, 0)
        log_text = self.log.read_text(encoding="utf-8")
        build_lines = [line for line in log_text.splitlines() if line.startswith("docker build ")]
        self.assertEqual(len(build_lines), 1)
        self.assertIn("--build-arg ITAMBOX_SOURCE=https://github.com/itambox-community/itambox-webapp", build_lines[0])
        self.assertNotIn("s3cr3t", log_text)


class CanonicalVerifyPolicyDocumentTests(unittest.TestCase):
    def test_devcontainer_keeps_the_compose_service_alive(self):
        config = json.loads(DEVCONTAINER.read_text(encoding="utf-8"))
        self.assertTrue(config.get("overrideCommand"), "docker-compose devcontainers default to overrideCommand false")
        self.assertEqual(config["dockerComposeFile"], "../docker-compose.verify.yml")
        self.assertEqual(config["service"], "verify")
        self.assertIn("uv sync --locked --group dev", config["postCreateCommand"])
        compose = COMPOSE.read_text(encoding="utf-8")
        self.assertIn('entrypoint: ["./scripts/canonical-verify.sh"]', compose)

    def test_compose_forwards_optional_gh_token_and_protects_the_socket_mount(self):
        compose = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("GH_TOKEN: ${GH_TOKEN:-}", compose)
        self.assertNotIn("- /var/run/docker.sock:/var/run/docker.sock", compose)
        self.assertIn("source: /var/run/docker.sock", compose)
        self.assertIn("create_host_path: false", compose)
        self.assertNotIn("never below the documented 4 GiB", compose)

    def test_documentation_matches_the_measured_memory_limits(self):
        verification = " ".join(VERIFICATION.read_text(encoding="utf-8").split())
        self.assertNotIn("at least 5 GiB", verification)
        self.assertIn("at least 8 GiB of available memory", verification)
        self.assertIn("ITAMBOX_VERIFY_MEMORY=4500m", verification)
        self.assertIn("PYTEST_WORKERS=2", verification)
        self.assertIn("4.5 GiB", verification)
        self.assertIn("GH_TOKEN", verification)
        self.assertIn("UNAVAILABLE", verification)
        self.assertIn("coverage-combined.json", verification)

    def test_runner_uses_canonical_source_url_and_combined_report(self):
        script = RUNNER.read_text(encoding="utf-8")
        self.assertNotIn("git config --get remote.origin.url", script)
        self.assertIn("https://github.com/itambox-community/itambox-webapp", script)
        self.assertIn('--coverage-json "$ARTIFACTS/coverage-combined.json"', script)
        self.assertIn("step_combined_coverage", script)
        self.assertNotIn("no PostgreSQL 16 target configured", script)


if __name__ == "__main__":
    unittest.main()
