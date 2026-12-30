"""Routing tests for the container entrypoint (``docker/entrypoint.sh``).

The entrypoint is executed with stub ``python`` and ``gunicorn`` executables on
``PATH`` so each role's startup guard and hand-over is observed end to end
without Docker, a database, or application dependencies. Every command writes
one line per invocation to a log file the tests assert against.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPOSITORY_ROOT / "docker" / "entrypoint.sh"

STUB_PYTHON = """#!/bin/sh
printf 'python %s\\n' "$*" >> "$STUB_LOG"
if [ "$1" = "manage.py" ] && [ "$2" = "startup_migrate" ] && [ "${STUB_FAIL_STARTUP:-0}" = "1" ]; then
    echo "simulated startup_migrate failure" >&2
    exit 1
fi
exit 0
"""

STUB_GUNICORN = """#!/bin/sh
printf 'gunicorn %s\\n' "$*" >> "$STUB_LOG"
exit 0
"""


@unittest.skipUnless(shutil.which("sh"), "POSIX sh is required for the entrypoint tests")
class DockerEntrypointRoutingTests(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.bindir = Path(self._temp_dir.name)
        self.log_path = self.bindir / "invocations.log"
        self._write_executable("python", STUB_PYTHON)
        self._write_executable("gunicorn", STUB_GUNICORN)

    def tearDown(self):
        self._temp_dir.cleanup()

    def _write_executable(self, name, content):
        path = self.bindir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _run(self, *args, env=None):
        merged_env = os.environ.copy()
        merged_env["PATH"] = f"{self.bindir}{os.pathsep}{merged_env.get('PATH', '')}"
        merged_env["STUB_LOG"] = str(self.log_path)
        for key in ("ITAMBOX_AUTO_MIGRATE", "STUB_FAIL_STARTUP", "WEB_CONCURRENCY"):
            merged_env.pop(key, None)
        merged_env.update(env or {})
        result = subprocess.run(
            ["sh", str(ENTRYPOINT), *args],
            env=merged_env,
            capture_output=True,
            text=True,
            check=False,
        )
        invocations = self.log_path.read_text(encoding="utf-8").splitlines() if self.log_path.exists() else []
        return result, invocations

    def test_default_command_is_web_and_applies_migrations_before_gunicorn(self):
        result, invocations = self._run()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(invocations), 2)
        self.assertEqual(invocations[0], "python manage.py startup_migrate --mode=apply")
        self.assertTrue(invocations[1].startswith("gunicorn core.wsgi:application --bind 0.0.0.0:8000"))
        self.assertIn("--workers 3", invocations[1])
        self.assertIn("--timeout 120", invocations[1])
        self.assertIn("--max-requests 1000", invocations[1])
        self.assertIn("--max-requests-jitter 100", invocations[1])

    def test_web_honours_gunicorn_tuning_environment(self):
        result, invocations = self._run(
            "web",
            env={"WEB_CONCURRENCY": "5"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--workers 5", invocations[1])

    def test_web_with_auto_migrate_false_runs_only_the_read_only_verify_guard(self):
        result, invocations = self._run("web", env={"ITAMBOX_AUTO_MIGRATE": "False"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(invocations[0], "python manage.py startup_migrate --mode=verify")
        self.assertTrue(invocations[1].startswith("gunicorn core.wsgi:application"))

    def test_web_with_truthy_auto_migrate_values_runs_the_apply_guard(self):
        for value in ("true", "TRUE", "True", "1", "t", "T", "yes", "YES", "y", "on", "ON"):
            with self.subTest(value=value):
                if self.log_path.exists():
                    self.log_path.unlink()
                result, invocations = self._run("web", env={"ITAMBOX_AUTO_MIGRATE": value})

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(invocations[0], "python manage.py startup_migrate --mode=apply")
                self.assertTrue(invocations[1].startswith("gunicorn core.wsgi:application"))

    def test_web_with_falsy_or_unrecognized_auto_migrate_values_fails_closed_to_verify(self):
        for value in ("False", "false", "0", "f", "no", "n", "off", "sometimes", ""):
            with self.subTest(value=value):
                if self.log_path.exists():
                    self.log_path.unlink()
                result, invocations = self._run("web", env={"ITAMBOX_AUTO_MIGRATE": value})

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(invocations[0], "python manage.py startup_migrate --mode=verify")

    def test_explicit_gunicorn_command_is_preserved_after_the_guard(self):
        gunicorn_args = ["gunicorn", "core.wsgi:application", "--bind", "0.0.0.0:9000", "--workers", "2"]

        result, invocations = self._run(*gunicorn_args, env={"ITAMBOX_AUTO_MIGRATE": "true"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(invocations[0], "python manage.py startup_migrate --mode=apply")
        self.assertEqual(invocations[1], "gunicorn core.wsgi:application --bind 0.0.0.0:9000 --workers 2")

    def test_migrate_role_applies_migrations_and_exits(self):
        result, invocations = self._run("migrate")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(invocations, ["python manage.py startup_migrate --mode=apply"])

    def test_worker_role_waits_for_schema_readiness_then_execs_qcluster(self):
        result, invocations = self._run("worker")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            invocations,
            [
                "python manage.py startup_migrate --mode=wait",
                "python manage.py qcluster",
            ],
        )

    def test_legacy_qcluster_command_waits_for_schema_readiness_before_exec(self):
        result, invocations = self._run("python", "manage.py", "qcluster")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            invocations,
            [
                "python manage.py startup_migrate --mode=wait",
                "python manage.py qcluster",
            ],
        )

    def test_other_management_commands_pass_through_without_database_access(self):
        for args in (
            ("python", "manage.py", "check"),
            ("python", "manage.py", "createsuperuser"),
            ("python", "manage.py", "plugins", "--check"),
            ("python", "manage.py", "migration_baseline_preflight"),
            ("sh", "-c", "echo eval-init"),
        ):
            with self.subTest(args=args):
                if self.log_path.exists():
                    self.log_path.unlink()
                result, invocations = self._run(*args)

                self.assertEqual(result.returncode, 0, result.stderr)
                if args[0] == "python":
                    self.assertEqual(invocations, [f"python {' '.join(args[1:])}"])
                else:
                    self.assertEqual(invocations, [])

    def test_failed_guard_blocks_gunicorn_and_worker_startup(self):
        for args in (("web",), ("gunicorn", "core.wsgi:application"), ("worker",), ("migrate",)):
            with self.subTest(args=args):
                if self.log_path.exists():
                    self.log_path.unlink()
                result, invocations = self._run(*args, env={"STUB_FAIL_STARTUP": "1"})

                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(invocations), 1)
                self.assertIn("startup_migrate", invocations[0])
                self.assertFalse(any(line.startswith("gunicorn") for line in invocations))
                self.assertNotIn("python manage.py qcluster", invocations)


if __name__ == "__main__":
    unittest.main()
