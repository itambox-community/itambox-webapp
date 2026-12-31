"""Real-PostgreSQL integration tests for the container startup migration flow.

The unit tests in ``test_startup_migration.py`` pin the orchestration branches;
this module proves the same behaviour against real PostgreSQL databases using
fresh scratch databases and real ``manage.py startup_migrate`` subprocesses:

* two ``apply`` processes plus one ``wait`` process racing against an
  unmigrated database serialize on the session advisory lock;
* interrupted and recorder-missing databases fail closed without DDL, and a
  worker with a free lock refuses to start after the grace period;
* compatible plugins are migrated by ``apply`` and checked by the post-check,
  a missing plugin migration fails ``verify``, version-incompatible plugins are
  skipped (``/health/`` reports ``plugins: skipped``) and defective plugins
  abort startup before any database migration runs.

Scratch databases are created through the test database server and dropped
again; the shared test database is never mutated.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import psycopg
import pytest
from django.conf import settings
from psycopg import sql

from core.migration_preflight import load_manifest
from core.startup import ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE

pytestmark = pytest.mark.serial_only

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_FIXTURES = Path(__file__).resolve().parent / "plugin_fixtures"
MIGRATION_PLUGIN_FIXTURES = Path(__file__).resolve().parents[3] / "scripts" / "tests" / "fixtures"
CURRENT_LEAF_IDS = tuple(load_manifest()["current_leaf_ids"])


def _interrupted_migration_ids():
    """One migration from each of the two newest schema-generation deltas.

    Removing them keeps the normalized baseline complete while matching no
    published generation, which is exactly the ``interrupted-or-unreleased-state``
    classification.
    """
    states = load_manifest()["known_release_states"]
    deltas = [
        sorted(set(current["migration_ids"]) - set(previous["migration_ids"]))
        for previous, current in zip(states, states[1:], strict=False)
    ]
    deltas = [delta for delta in deltas if delta]
    assert len(deltas) >= 2, deltas
    return [deltas[-1][0], deltas[-2][0]]


TEST_SECRET_KEY = "wp4-startup-migration-runtime-test-key-0123456789abcdef0123456789"

HEALTH_PROBE = textwrap.dedent(
    """
    import json
    import django
    django.setup()
    from django.conf import settings
    from django.test import RequestFactory
    from itambox.views.utility import health

    response = health(RequestFactory().get("/health/"))
    print("PROBE" + json.dumps({
        "active": list(settings.PLUGINS_ACTIVE),
        "disabled": list(settings.PLUGINS_DISABLED),
        "installed": [app for app in settings.INSTALLED_APPS if app.startswith("fx")],
        "status_code": response.status_code,
        "payload": json.loads(response.content),
    }))
    """
)


def _new_database_name(prefix):
    return f"wp4_{prefix}_{uuid.uuid4().hex[:12]}"


def _admin_kwargs():
    database = settings.DATABASES["default"]
    options = database.get("OPTIONS") or {}
    kwargs = {
        "dbname": "postgres",
        "user": database.get("USER") or "",
        "password": database.get("PASSWORD") or "",
    }
    if database.get("HOST"):
        kwargs["host"] = database["HOST"]
    if database.get("PORT"):
        kwargs["port"] = str(database["PORT"])
    if options.get("sslmode"):
        kwargs["sslmode"] = options["sslmode"]
    return kwargs


def _database_kwargs(database_name):
    kwargs = _admin_kwargs()
    kwargs["dbname"] = database_name
    return kwargs


def _create_database(name, *, template=None):
    statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    if template is not None:
        statement += sql.SQL(" TEMPLATE {}").format(sql.Identifier(template))
    with psycopg.connect(**_admin_kwargs(), autocommit=True) as connection:
        connection.execute(statement)


def _drop_database(name):
    with psycopg.connect(**_admin_kwargs(), autocommit=True) as connection:
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _query(database_name, statement, params=None):
    with psycopg.connect(**_database_kwargs(database_name)) as connection:
        return connection.execute(statement, params).fetchall()


def _subprocess_env(database_name, *, plugins=None, lock_timeout=None):
    database = settings.DATABASES["default"]
    options = database.get("OPTIONS") or {}
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ITAMBOX_", "PYTEST_"))}
    env.update(
        {
            "DJANGO_SETTINGS_MODULE": "core.settings",
            "ITAMBOX_ENV": "dev",
            "ITAMBOX_SECRET_KEY": TEST_SECRET_KEY,
            "ITAMBOX_DB_NAME": database_name,
            "ITAMBOX_DB_USER": database.get("USER") or "",
            "ITAMBOX_DB_PASSWORD": database.get("PASSWORD") or "",
            "ITAMBOX_DB_HOST": database.get("HOST") or "localhost",
            "ITAMBOX_DB_PORT": str(database.get("PORT") or "5432"),
            "ITAMBOX_DB_SSLMODE": options.get("sslmode") or "disable",
            "PYTHONPATH": os.pathsep.join([str(PLUGIN_FIXTURES), str(MIGRATION_PLUGIN_FIXTURES)]),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if plugins:
        env["ITAMBOX_PLUGINS"] = plugins
    if lock_timeout is not None:
        env["ITAMBOX_MIGRATE_LOCK_TIMEOUT"] = str(lock_timeout)
    return env


def _run_manage(database_name, *args, plugins=None, lock_timeout=None, timeout=300):
    return subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=PROJECT_ROOT,
        env=_subprocess_env(database_name, plugins=plugins, lock_timeout=lock_timeout),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _output(result):
    return (result.stdout or "") + (result.stderr or "")


def _assert_no_traceback(result):
    combined = _output(result)
    assert "Traceback (most recent call last)" not in combined, combined


@pytest.fixture(scope="module")
def migrated_template_database():
    """One fully migrated scratch database, cloned cheaply by the mutation tests."""
    name = _new_database_name("template")
    _create_database(name)
    try:
        result = _run_manage(name, "startup_migrate", "--mode=apply", timeout=300)
        assert result.returncode == 0, _output(result)
        yield name
    finally:
        _drop_database(name)


@pytest.fixture
def clone_database(migrated_template_database):
    created = []

    def _clone(prefix):
        name = _new_database_name(prefix)
        _create_database(name, template=migrated_template_database)
        created.append(name)
        return name

    yield _clone
    for name in created:
        _drop_database(name)


def test_parallel_app_replicas_and_worker_serialize_on_the_advisory_lock():
    database = _new_database_name("race")
    _create_database(database)
    try:
        env = _subprocess_env(database, lock_timeout=300)
        commands = {
            "app-1": ["manage.py", "startup_migrate", "--mode=apply"],
            "app-2": ["manage.py", "startup_migrate", "--mode=apply"],
            "worker": ["manage.py", "startup_migrate", "--mode=wait"],
        }
        processes = {
            label: subprocess.Popen(
                [sys.executable, *args],
                cwd=PROJECT_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for label, args in commands.items()
        }
        results = {}
        for label, process in processes.items():
            stdout, stderr = process.communicate(timeout=300)
            results[label] = (process.returncode, stdout + stderr)

        for label, (returncode, output) in results.items():
            assert returncode == 0, f"{label} exited {returncode}:\n{output}"

        app_outputs = [results["app-1"][1], results["app-2"][1]]
        app_lane = "\n".join(app_outputs)
        assert app_lane.count("FRESH DATABASE DETECTED") == 1, app_lane
        assert app_lane.count("schema is current; skipping migrate") == 1, app_lane
        for output in app_outputs:
            assert "startup_migrate: [apply] schema is current and no migrations are pending" in output, output
            assert "post-check failed" not in output, output
            assert "Traceback (most recent call last)" not in output, output

        worker_output = results["worker"][1]
        assert "startup_migrate: [wait] schema is current; starting the worker" in worker_output, worker_output
        assert "Traceback (most recent call last)" not in worker_output, worker_output

        applied = {f"{app}.{name}" for app, name in _query(database, "SELECT app, name FROM django_migrations")}
        assert set(CURRENT_LEAF_IDS) <= applied
        lock_rows = _query(
            database,
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = %s::oid "
            "AND objid = %s::oid AND objsubid = 2 AND granted",
            (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE),
        )[0][0]
        assert lock_rows == 0

        verify = _run_manage(database, "startup_migrate", "--mode=verify", timeout=120)
        assert verify.returncode == 0, _output(verify)
        assert "startup_migrate: [verify] schema is current and no migrations are pending" in verify.stdout
    finally:
        _drop_database(database)


def test_interrupted_partial_migration_fails_closed_without_ddl(clone_database):
    database = clone_database("interrupted")
    removed_ids = _interrupted_migration_ids()
    with psycopg.connect(**_database_kwargs(database)) as connection:
        deleted = connection.execute(
            "DELETE FROM django_migrations WHERE app || '.' || name = ANY(%s::text[]) RETURNING app, name",
            (removed_ids,),
        ).fetchall()
        connection.commit()
    assert len(deleted) == 2, deleted

    migrations_before = _query(database, "SELECT app, name FROM django_migrations ORDER BY app, name")
    tables_before = _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")

    for mode in ("apply", "verify"):
        result = _run_manage(database, "startup_migrate", f"--mode={mode}", timeout=120)
        output = _output(result)
        assert result.returncode != 0, f"{mode} accepted an interrupted database state:\n{output}"
        assert "interrupted-or-unreleased-state" in output, output
        assert "INTERRUPTED_OR_UNRELEASED_STATE" in output, output
        assert "Restore the verified predecessor backup" in output, output
        assert "FRESH DATABASE DETECTED" not in output, output
        _assert_no_traceback(result)
        assert _query(database, "SELECT app, name FROM django_migrations ORDER BY app, name") == migrations_before
        assert (
            _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
            == tables_before
        )


def test_recorder_missing_on_populated_database_fails_closed_without_ddl(clone_database):
    database = clone_database("recorder_missing")
    with psycopg.connect(**_database_kwargs(database)) as connection:
        connection.execute("DELETE FROM django_migrations")
        connection.commit()

    tables_before = _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    assert tables_before

    for mode in ("apply", "verify"):
        result = _run_manage(database, "startup_migrate", f"--mode={mode}", timeout=120)
        output = _output(result)
        assert result.returncode != 0, f"{mode} accepted a populated database without recorder rows:\n{output}"
        assert "recorder-missing-on-populated-db" in output, output
        assert "RECORDER_MISSING_ON_POPULATED_DB" in output, output
        assert "django_migrations has no first-party rows" in output, output
        assert "FRESH DATABASE DETECTED" not in output, output
        _assert_no_traceback(result)
        assert _query(database, "SELECT count(*) FROM django_migrations")[0][0] == 0
        assert (
            _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
            == tables_before
        )


def test_worker_with_free_lock_on_unmigrated_database_fails_after_grace_period():
    database = _new_database_name("worker_wait")
    _create_database(database)
    try:
        started = time.monotonic()
        result = _run_manage(database, "startup_migrate", "--mode=wait", timeout=60)
        elapsed = time.monotonic() - started
        output = _output(result)
        assert result.returncode != 0, output
        assert "the schema is not current and no migration is running" in output, output
        assert "advisory lock is free" in output, output
        assert "refusing to start the worker" in output, output
        assert elapsed >= 8.0, f"worker failed before the grace period ({elapsed:.1f}s)"
        _assert_no_traceback(result)
        tables = _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        assert tables == [], f"worker created database objects:\n{output}"
    finally:
        _drop_database(database)


def test_compatible_plugin_migration_is_applied_by_apply_and_required_by_verify(clone_database):
    database = clone_database("plugin_compatible")

    apply_result = _run_manage(database, "startup_migrate", "--mode=apply", plugins="fxmig_plugin", timeout=180)
    apply_output = _output(apply_result)
    assert apply_result.returncode == 0, apply_output
    assert (
        "schema is current but 1 migration(s) are pending across installed apps: "
        "fxmig_plugin.0001_initial; applying migrations" in apply_output
    ), apply_output
    assert "startup_migrate: [apply] schema is current and no migrations are pending" in apply_output, apply_output
    assert (
        _query(database, "SELECT count(*) FROM django_migrations WHERE app = 'fxmig_plugin' AND name = '0001_initial'")[
            0
        ][0]
        == 1
    )
    assert _query(database, "SELECT to_regclass('public.fxmig_plugin_smokerecord')")[0][0] is not None

    verify_result = _run_manage(database, "startup_migrate", "--mode=verify", plugins="fxmig_plugin", timeout=120)
    assert verify_result.returncode == 0, _output(verify_result)
    assert "startup_migrate: [verify] schema is current and no migrations are pending" in verify_result.stdout

    with psycopg.connect(**_database_kwargs(database)) as connection:
        connection.execute("DELETE FROM django_migrations WHERE app = 'fxmig_plugin'")
        connection.commit()
    tables_before = _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")

    missing_result = _run_manage(database, "startup_migrate", "--mode=verify", plugins="fxmig_plugin", timeout=120)
    missing_output = _output(missing_result)
    assert missing_result.returncode != 0, f"verify accepted a missing plugin migration:\n{missing_output}"
    assert "schema is not ready" in missing_output, missing_output
    assert "1 pending migration(s): fxmig_plugin.0001_initial" in missing_output, missing_output
    _assert_no_traceback(missing_result)
    assert _query(database, "SELECT count(*) FROM django_migrations WHERE app = 'fxmig_plugin'")[0][0] == 0
    assert (
        _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
        == tables_before
    )


def _probe_health(database_name, *, plugins):
    completed = subprocess.run(
        [sys.executable, "-c", HEALTH_PROBE],
        cwd=PROJECT_ROOT,
        env=_subprocess_env(database_name, plugins=plugins),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    for line in completed.stdout.splitlines():
        if line.startswith("PROBE"):
            return json.loads(line[len("PROBE") :]), completed.stderr
    raise AssertionError("no probe output\nstdout:\n%s\nstderr:\n%s" % (completed.stdout, completed.stderr))


def test_version_incompatible_plugin_is_skipped_and_health_reports_skipped(clone_database):
    database = clone_database("plugin_skipped")

    apply_result = _run_manage(database, "startup_migrate", "--mode=apply", plugins="fxskip_range", timeout=120)
    apply_output = _output(apply_result)
    assert apply_result.returncode == 0, apply_output
    assert "schema is current; skipping migrate" in apply_output, apply_output
    assert _query(database, "SELECT count(*) FROM django_migrations WHERE app = 'fxskip_range'")[0][0] == 0

    verify_result = _run_manage(database, "startup_migrate", "--mode=verify", plugins="fxskip_range", timeout=120)
    verify_output = _output(verify_result)
    assert verify_result.returncode == 0, verify_output
    assert "pending migration(s)" not in verify_output, verify_output
    assert "fxskip_range.0001_initial" not in verify_output, verify_output
    assert "supports ITAMbox" in verify_output, verify_output
    assert "was not loaded" in verify_output, verify_output

    payload, stderr = _probe_health(database, plugins="fxskip_range")
    assert payload["active"] == [], payload
    assert payload["disabled"] == ["fxskip_range"], payload
    assert payload["installed"] == [], payload
    assert payload["status_code"] == 200, payload
    assert payload["payload"] == {"status": "ok", "checks": {"database": "ok", "plugins": "skipped"}}, payload
    assert "supports ITAMbox" in stderr, stderr


@pytest.mark.parametrize(
    ("plugin", "phase"),
    [
        ("fxbad_config", "resolve"),
        ("fxbad_compose", "compose"),
        ("fxbad_ready", "ready"),
    ],
)
def test_defective_plugin_aborts_startup_before_database_migration(plugin, phase):
    database = _new_database_name("plugin_defective")
    _create_database(database)
    try:
        result = _run_manage(database, "startup_migrate", "--mode=apply", plugins=plugin, timeout=120)
        output = _output(result)
        assert result.returncode != 0, f"defective plugin {plugin} was accepted:\n{output}"
        assert "PluginStartupError" in output, output
        assert f'Plugin "{plugin}" failed during {phase}' in output, output
        assert "FRESH DATABASE DETECTED" not in output, output
        assert "startup_migrate: [apply]" not in output, output
        assert _query(database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'") == []
    finally:
        _drop_database(database)
