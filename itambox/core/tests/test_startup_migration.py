"""Contracts for the fail-closed startup migration runner and its command."""

from __future__ import annotations

import io
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psycopg
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import ConnectionDoesNotExist
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from core import startup
from core.migration_preflight import PreflightResult
from core.startup import (
    ADVISORY_LOCK_KEY,
    ADVISORY_LOCK_NAMESPACE,
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    StartupMigrationError,
    acquire_advisory_lock,
    advisory_lock_held,
    apply_migrations_safely,
    collect_preflight_result,
    format_pending_migrations,
    is_retryable_connection_error,
    lock_timeout_seconds,
    open_dedicated_connection,
    parse_lock_timeout,
    pending_migration_ids,
    release_advisory_lock,
    run_startup_migrate,
    safe_error_message,
    schema_is_ready,
    schema_readiness_problems,
    wait_for_database,
)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeCursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []
        self.closed = 0

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        item = self.results.pop(0) if self.results else (None,)
        if isinstance(item, Exception):
            raise item
        return FakeCursor(item)

    def close(self):
        self.closed += 1


def _result(
    state,
    *,
    reason_code="TEST",
    remediation="remediation text",
    recognized_origin=None,
    pending_ids=(),
    exit_code=None,
):
    return PreflightResult(
        state=state,
        reason_code=reason_code,
        exit_code=exit_code if exit_code is not None else (0 if state == "current" else 1),
        counts={},
        remediation=remediation,
        recognized_origin=recognized_origin,
        pending_ids=tuple(pending_ids),
    )


def _low_rand(low, high):
    return low


class LockTimeoutParsingTests(SimpleTestCase):
    def test_unset_or_blank_timeout_uses_the_default(self):
        for raw in (None, "", "   "):
            with self.subTest(raw=raw):
                self.assertEqual(parse_lock_timeout(raw), DEFAULT_LOCK_TIMEOUT_SECONDS)
                self.assertEqual(DEFAULT_LOCK_TIMEOUT_SECONDS, 300.0)

    def test_positive_timeout_values_are_accepted(self):
        self.assertEqual(parse_lock_timeout("5"), 5.0)
        self.assertEqual(parse_lock_timeout("0.25"), 0.25)

    def test_invalid_or_non_positive_timeouts_fail_closed(self):
        for raw in ("abc", "0", "-5", "nan", "inf"):
            with self.subTest(raw=raw):
                with self.assertRaisesMessage(StartupMigrationError, "ITAMBOX_MIGRATE_LOCK_TIMEOUT"):
                    parse_lock_timeout(raw)

    def test_lock_timeout_reads_the_environment(self):
        with patch.dict(os.environ, {"ITAMBOX_MIGRATE_LOCK_TIMEOUT": "42"}):
            self.assertEqual(lock_timeout_seconds(), 42.0)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ITAMBOX_MIGRATE_LOCK_TIMEOUT", None)
            self.assertEqual(lock_timeout_seconds(), DEFAULT_LOCK_TIMEOUT_SECONDS)


class ConnectionContractTests(SimpleTestCase):
    def test_conninfo_builds_libpq_parameters_from_django_settings(self):
        settings_dict = {
            "NAME": "itambox",
            "USER": "itambox",
            "PASSWORD": "secret",
            "HOST": "db",
            "PORT": "5432",
            "OPTIONS": {"sslmode": "require"},
        }
        conninfo = startup._connection_conninfo(settings_dict, connect_timeout=4.2)

        self.assertIn("dbname=itambox", conninfo)
        self.assertIn("user=itambox", conninfo)
        self.assertIn("host=db", conninfo)
        self.assertIn("port=5432", conninfo)
        self.assertIn("sslmode=require", conninfo)
        self.assertIn("connect_timeout=5", conninfo)
        self.assertIn("application_name=itambox-startup-migrate", conninfo)

    def test_conninfo_omits_empty_fields_and_tolerates_missing_options(self):
        conninfo = startup._connection_conninfo({"NAME": "itambox", "PASSWORD": "", "OPTIONS": None}, connect_timeout=1)

        self.assertIn("dbname=itambox", conninfo)
        self.assertNotIn("password=", conninfo)
        self.assertNotIn("host=", conninfo)
        self.assertNotIn("sslmode=", conninfo)
        self.assertIn("connect_timeout=1", conninfo)

    def test_dedicated_connection_is_autocommit_with_tcp_keepalives(self):
        settings_dict = {"NAME": "itambox", "USER": "itambox", "HOST": "localhost", "PORT": "5432"}
        with patch.object(startup.psycopg, "connect") as connect:
            connect.return_value = object()
            result = open_dedicated_connection(settings_dict, connect_timeout=3)

        self.assertIs(result, connect.return_value)
        args, kwargs = connect.call_args
        self.assertIn("dbname=itambox", args[0])
        self.assertEqual(
            kwargs,
            {
                "autocommit": True,
                "keepalives": 1,
                "keepalives_idle": 10,
                "keepalives_interval": 5,
                "keepalives_count": 3,
            },
        )

    def test_safe_error_message_redacts_configured_password_and_uses_first_line(self):
        exc = RuntimeError("first line with hunter2\nsecond line")

        message = safe_error_message(exc, {"PASSWORD": "hunter2"})

        self.assertEqual(message, "RuntimeError: first line with [redacted]")
        self.assertNotIn("hunter2", message)
        self.assertNotIn("second line", message)

    def test_safe_error_message_handles_empty_and_passwordless_errors(self):
        self.assertEqual(safe_error_message(RuntimeError(""), {"PASSWORD": "x"}), "RuntimeError")
        self.assertEqual(safe_error_message(RuntimeError("boom"), {}), "RuntimeError: boom")
        self.assertEqual(safe_error_message(RuntimeError("boom"), {"PASSWORD": ""}), "RuntimeError: boom")

    def test_transient_connection_failures_are_retryable(self):
        self.assertTrue(
            is_retryable_connection_error(psycopg.OperationalError("connection failed: Connection refused"))
        )
        self.assertTrue(
            is_retryable_connection_error(psycopg.errors.CannotConnectNow("the database system is starting up"))
        )

    def test_auth_tls_and_configuration_failures_are_not_retryable(self):
        cases = [
            psycopg.OperationalError('connection failed: FATAL:  password authentication failed for user "itambox"'),
            psycopg.OperationalError("server does not support SSL, but SSL was required"),
            psycopg.OperationalError('root certificate file "/x.pem" does not exist'),
            psycopg.errors.InvalidPassword("invalid password"),
            psycopg.errors.InsufficientPrivilege("permission denied for database"),
            ValueError("unexpected"),
        ]
        for exc in cases:
            with self.subTest(exc=str(exc)):
                self.assertFalse(is_retryable_connection_error(exc))


class DatabaseReachabilityWaitTests(SimpleTestCase):
    def test_reachable_database_returns_the_probed_connection(self):
        connection_obj = FakeConnection([(1,)])

        result = wait_for_database(
            {"NAME": "itambox"},
            5.0,
            open_connection=lambda settings, connect_timeout: connection_obj,
        )

        self.assertIs(result, connection_obj)
        self.assertEqual(connection_obj.calls[0][0], "SELECT 1")
        self.assertEqual(connection_obj.closed, 0)

    def test_transient_failure_is_retried_and_the_connection_is_closed(self):
        failed = FakeConnection([psycopg.OperationalError("connection failed: Connection refused")])
        healthy = FakeConnection([(1,)])
        clock = FakeClock()
        attempts = []

        def open_connection(settings, connect_timeout):
            attempts.append(connect_timeout)
            return failed if len(attempts) == 1 else healthy

        result = wait_for_database(
            {"NAME": "itambox"},
            5.0,
            open_connection=open_connection,
            clock=clock,
            sleep=clock.sleep,
            rand=_low_rand,
        )

        self.assertIs(result, healthy)
        self.assertEqual(failed.closed, 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(clock.sleeps, [0.25])

    def test_permanent_connection_failure_aborts_without_retry(self):
        error = psycopg.OperationalError('connection failed: FATAL:  password authentication failed for user "itambox"')
        attempts = []
        clock = FakeClock()
        settings_dict = {"NAME": "itambox", "PASSWORD": "hunter2"}

        def open_connection(settings, connect_timeout):
            attempts.append(connect_timeout)
            raise error

        with self.assertRaisesMessage(StartupMigrationError, "database connection failed"):
            wait_for_database(
                settings_dict,
                5.0,
                open_connection=open_connection,
                clock=clock,
                sleep=clock.sleep,
                rand=_low_rand,
            )

        self.assertEqual(len(attempts), 1)
        self.assertEqual(clock.sleeps, [])

    def test_non_transport_errors_fail_closed(self):
        def open_connection(settings, connect_timeout):
            raise ValueError("bad config")

        with self.assertRaisesMessage(StartupMigrationError, "database connection failed"):
            wait_for_database({"NAME": "itambox"}, 5.0, open_connection=open_connection)

    def test_retryable_failures_time_out_at_the_configured_deadline(self):
        clock = FakeClock()
        attempts = []

        def open_connection(settings, connect_timeout):
            attempts.append(connect_timeout)
            raise psycopg.OperationalError("connection failed: Connection refused")

        with self.assertRaisesMessage(StartupMigrationError, "database not reachable within 0.5s"):
            wait_for_database(
                {"NAME": "itambox"},
                0.5,
                open_connection=open_connection,
                clock=clock,
                sleep=clock.sleep,
                rand=_low_rand,
            )

        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(clock.now, 0.5)

    def test_unexpected_probe_result_fails_closed_and_closes_the_connection(self):
        connection_obj = FakeConnection([(0,)])

        with self.assertRaisesMessage(StartupMigrationError, "unexpected result"):
            wait_for_database(
                {"NAME": "itambox"},
                5.0,
                open_connection=lambda settings, connect_timeout: connection_obj,
            )

        self.assertEqual(connection_obj.closed, 1)


class AdvisoryLockTests(SimpleTestCase):
    def test_lock_is_acquired_on_the_first_attempt(self):
        connection_obj = FakeConnection([(True,)])

        acquire_advisory_lock(connection_obj, 5.0)

        sql, params = connection_obj.calls[0]
        self.assertIn("pg_try_advisory_lock", sql)
        self.assertEqual(params, (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE))

    def test_lock_polling_uses_jittered_delays_until_acquired(self):
        connection_obj = FakeConnection([(False,), (None,), (True,)])
        clock = FakeClock()

        acquire_advisory_lock(connection_obj, 5.0, clock=clock, sleep=clock.sleep, rand=_low_rand)

        self.assertEqual(len(connection_obj.calls), 3)
        self.assertEqual(clock.sleeps, [0.25, 0.25])

    def test_lock_timeout_fails_closed(self):
        connection_obj = FakeConnection([(False,)] * 10)
        clock = FakeClock()

        with self.assertRaisesMessage(StartupMigrationError, "waiting for the migration advisory lock"):
            acquire_advisory_lock(connection_obj, 0.5, clock=clock, sleep=clock.sleep, rand=_low_rand)

        self.assertEqual(clock.now, 0.5)
        self.assertGreaterEqual(len(connection_obj.calls), 2)

    def test_release_reports_the_server_result(self):
        self.assertTrue(release_advisory_lock(FakeConnection([(True,)])))
        self.assertFalse(release_advisory_lock(FakeConnection([(False,)])))
        self.assertFalse(release_advisory_lock(FakeConnection([None])))

    def test_release_failure_after_a_dropped_connection_returns_false(self):
        connection_obj = FakeConnection([psycopg.OperationalError("connection lost")])
        self.assertFalse(release_advisory_lock(connection_obj))

    def test_advisory_lock_held_reads_the_pg_locks_probe(self):
        self.assertTrue(advisory_lock_held(FakeConnection([(True,)])))
        self.assertFalse(advisory_lock_held(FakeConnection([(False,)])))
        self.assertFalse(advisory_lock_held(FakeConnection([None])))

        connection_obj = FakeConnection([(False,)])
        advisory_lock_held(connection_obj)
        sql, params = connection_obj.calls[0]
        self.assertIn("pg_locks", sql)
        self.assertEqual(params, (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE))


class PreflightAndReadinessTests(SimpleTestCase):
    def test_manifest_errors_fail_closed(self):
        with patch.object(startup, "load_manifest", side_effect=ValueError("bad manifest")):
            result = collect_preflight_result("postflight")
        self.assertEqual(result.state, "migration-preflight-manifest-invalid")
        self.assertEqual(result.exit_code, 1)

    def test_unavailable_recorder_fails_closed(self):
        with patch.object(startup, "load_manifest", return_value={"first_party_apps": ["assets"]}):
            with patch.object(startup, "MigrationRecorder") as recorder_cls:
                recorder_cls.return_value.has_table.return_value = True
                recorder_cls.return_value.applied_migrations.side_effect = DatabaseError("unavailable")
                result = collect_preflight_result("upgrade")
        self.assertEqual(result.state, "migration-recorder-unavailable")
        self.assertEqual(result.exit_code, 1)

    def test_classification_errors_fail_closed(self):
        fake_connection = MagicMock()
        fake_connection.introspection.table_names.return_value = []
        fake_connections = MagicMock()
        fake_connections.__getitem__.return_value = fake_connection
        with patch.object(startup, "connections", fake_connections):
            with patch.object(startup, "load_manifest", return_value={"first_party_apps": ["assets"]}):
                with patch.object(startup, "MigrationRecorder") as recorder_cls:
                    recorder_cls.return_value.has_table.return_value = False
                    with patch.object(startup, "classify_applied_migrations", side_effect=ValueError("broken")):
                        result = collect_preflight_result("upgrade")
        self.assertEqual(result.state, "migration-preflight-manifest-invalid")

    def test_empty_recorder_probes_application_tables_for_fresh_versus_populated(self):
        for table_names, expected_state in (
            (["django_migrations", "assets_asset"], "recorder-missing-on-populated-db"),
            (["django_migrations"], "fresh-database"),
        ):
            with self.subTest(expected_state=expected_state):
                fake_connection = MagicMock()
                fake_connection.introspection.table_names.return_value = table_names
                fake_connections = MagicMock()
                fake_connections.__getitem__.return_value = fake_connection
                with patch.object(startup, "connections", fake_connections):
                    with patch.object(startup, "MigrationRecorder") as recorder_cls:
                        recorder_cls.return_value.has_table.return_value = False
                        result = collect_preflight_result("upgrade")
                self.assertEqual(result.state, expected_state)

    def test_readiness_problems_combine_preflight_and_pending_plan(self):
        with patch.object(startup, "collect_preflight_result", return_value=_result("current")):
            with patch.object(startup, "pending_migration_ids", return_value=[]):
                self.assertEqual(schema_readiness_problems(), [])

        with patch.object(
            startup,
            "collect_preflight_result",
            return_value=_result("upgrade-ready", reason_code="UPGRADE_READY", remediation="Run migrate."),
        ) as preflight:
            with patch.object(startup, "pending_migration_ids", return_value=["assets.0001", "core.0002"]):
                problems = schema_readiness_problems()

        preflight.assert_called_once_with("postflight")
        self.assertEqual(len(problems), 2)
        self.assertIn("upgrade-ready", problems[0])
        self.assertIn("UPGRADE_READY", problems[0])
        self.assertIn("2 pending migration(s): assets.0001, core.0002", problems[1])

    def test_pending_migrations_alone_are_a_readiness_problem(self):
        with patch.object(startup, "collect_preflight_result", return_value=_result("current")):
            with patch.object(startup, "pending_migration_ids", return_value=["django_q.0001"]):
                problems = schema_readiness_problems()
        self.assertEqual(problems, ["1 pending migration(s): django_q.0001"])

    def test_readiness_problems_report_pending_check_database_errors_without_a_traceback(self):
        for error in (DatabaseError("recorder unavailable"), ConnectionDoesNotExist("connection missing")):
            with self.subTest(error=type(error).__name__):
                with patch.object(
                    startup,
                    "collect_preflight_result",
                    return_value=_result(
                        "migration-recorder-unavailable",
                        reason_code="MIGRATION_RECORDER_UNAVAILABLE",
                        remediation="Restore the verified backup.",
                    ),
                ):
                    with patch.object(startup, "pending_migration_ids", side_effect=error):
                        problems = schema_readiness_problems()

                self.assertEqual(len(problems), 2)
                self.assertIn("migration-recorder-unavailable", problems[0])
                self.assertEqual(problems[1], f"pending migration check failed: {type(error).__name__}")

    def test_schema_is_ready_short_circuits_on_non_current_preflight(self):
        with patch.object(startup, "collect_preflight_result", return_value=_result("upgrade-ready")) as preflight:
            with patch.object(startup, "pending_migration_ids") as pending:
                self.assertFalse(schema_is_ready())

        preflight.assert_called_once_with("postflight")
        pending.assert_not_called()

    def test_schema_is_ready_requires_an_empty_pending_plan(self):
        with patch.object(startup, "collect_preflight_result", return_value=_result("current")):
            with patch.object(startup, "pending_migration_ids", return_value=[]):
                self.assertTrue(schema_is_ready())
            with patch.object(startup, "pending_migration_ids", return_value=["plugin.0001"]):
                self.assertFalse(schema_is_ready())

    def test_pending_list_is_bounded_for_logs(self):
        self.assertEqual(format_pending_migrations(["a.1", "b.2"]), "a.1, b.2")
        pending = [f"app.{index:04d}" for index in range(12)]
        rendered = format_pending_migrations(pending)
        self.assertIn("app.0009", rendered)
        self.assertIn("(+2 more)", rendered)
        self.assertNotIn("app.0010", rendered)

    def test_pending_migration_ids_formats_every_planned_node(self):
        migration_a = SimpleNamespace(app_label="assets", name="0001_initial")
        migration_b = SimpleNamespace(app_label="django_q", name="0010_update")
        executor = MagicMock()
        executor.loader.graph.leaf_nodes.return_value = [("assets", "0001_initial"), ("django_q", "0010_update")]
        executor.migration_plan.return_value = [(migration_a, False), (migration_b, False)]
        with patch.object(startup, "MigrationExecutor", return_value=executor):
            self.assertEqual(pending_migration_ids(), ["assets.0001_initial", "django_q.0010_update"])


class ApplyFlowTests(SimpleTestCase):
    def _run_apply(
        self,
        *,
        result,
        problems=None,
        migrate_error=None,
        lock_error=None,
        pending=None,
        pending_error=None,
    ):
        connection_obj = FakeConnection()
        output = []
        patches = [
            patch.object(startup, "wait_for_database", return_value=connection_obj),
            patch.object(startup, "collect_preflight_result", return_value=result),
            patch.object(
                startup,
                "pending_migration_ids",
                return_value=list(pending or []),
                side_effect=pending_error,
            ),
            patch.object(startup, "schema_readiness_problems", return_value=list(problems or [])),
            patch.object(startup, "acquire_advisory_lock", side_effect=lock_error),
            patch.object(startup, "apply_migrations_safely", side_effect=migrate_error),
            patch.object(startup, "release_advisory_lock", return_value=True),
        ]
        mocks = {}
        for item in patches:
            mocks[item.attribute] = item.start()
        error = None
        try:
            startup._run_apply({"NAME": "itambox"}, 300.0, output.append)
        except StartupMigrationError as exc:
            error = exc
        finally:
            for item in patches:
                item.stop()
        return {"error": error, "output": output, "connection": connection_obj, "mocks": mocks}

    def test_current_schema_skips_migrate_and_verifies_readiness(self):
        outcome = self._run_apply(result=_result("current"))

        self.assertIsNone(outcome["error"])
        self.assertIn("startup_migrate: [apply] schema is current; skipping migrate", outcome["output"])
        self.assertIn("startup_migrate: [apply] schema is current and no migrations are pending", outcome["output"])
        outcome["mocks"]["pending_migration_ids"].assert_called_once_with()
        outcome["mocks"]["apply_migrations_safely"].assert_not_called()
        outcome["mocks"]["release_advisory_lock"].assert_called_once_with(outcome["connection"])
        self.assertEqual(outcome["connection"].closed, 1)

    def test_current_first_party_schema_applies_pending_migrations_of_other_installed_apps(self):
        outcome = self._run_apply(
            result=_result("current"),
            pending=["django_q.0001_initial", "itambox_icecat.0001_initial"],
        )

        self.assertIsNone(outcome["error"])
        self.assertTrue(
            any(
                "schema is current but 2 migration(s) are pending across installed apps: "
                "django_q.0001_initial, itambox_icecat.0001_initial; applying migrations" in line
                for line in outcome["output"]
            ),
            outcome["output"],
        )
        self.assertNotIn("skipping migrate", "\n".join(outcome["output"]))
        outcome["mocks"]["apply_migrations_safely"].assert_called_once_with({"NAME": "itambox"})
        outcome["mocks"]["release_advisory_lock"].assert_called_once_with(outcome["connection"])
        self.assertEqual(outcome["connection"].closed, 1)
        self.assertEqual(
            outcome["output"][-1],
            "startup_migrate: [apply] schema is current and no migrations are pending",
        )

    def test_fresh_database_logs_a_banner_and_applies_migrations(self):
        outcome = self._run_apply(result=_result("fresh-database"))

        self.assertIsNone(outcome["error"])
        self.assertTrue(any("FRESH DATABASE DETECTED" in line for line in outcome["output"]))
        outcome["mocks"]["apply_migrations_safely"].assert_called_once_with({"NAME": "itambox"})
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_upgrade_ready_logs_origin_and_pending_ids_then_migrates(self):
        result = _result(
            "upgrade-ready",
            recognized_origin="1.2.0",
            pending_ids=("assets.0001", "core.0002"),
        )

        outcome = self._run_apply(result=result)

        self.assertIsNone(outcome["error"])
        line = next(line for line in outcome["output"] if "upgrade-ready from schema generation" in line)
        self.assertIn("1.2.0", line)
        self.assertIn("2 pending migration(s): assets.0001, core.0002", line)
        outcome["mocks"]["apply_migrations_safely"].assert_called_once()

    def test_fail_closed_states_abort_without_ddl_but_release_the_lock(self):
        states = (
            "recorder-missing-on-populated-db",
            "checkpoint-required",
            "interrupted-or-unreleased-state",
            "unsupported-pre-1-0-state",
            "partial-normalized-baseline",
            "mixed-or-unknown-first-party-state",
        )
        for state in states:
            with self.subTest(state=state):
                result = _result(state, reason_code="REFUSED", remediation="Restore the verified backup.")

                outcome = self._run_apply(result=result)

                self.assertIsInstance(outcome["error"], StartupMigrationError)
                self.assertIn(state, str(outcome["error"]))
                self.assertIn("Restore the verified backup.", str(outcome["error"]))
                outcome["mocks"]["apply_migrations_safely"].assert_not_called()
                outcome["mocks"]["release_advisory_lock"].assert_called_once()
                self.assertEqual(outcome["connection"].closed, 1)

    def test_post_check_failure_fails_closed_and_releases_the_lock(self):
        outcome = self._run_apply(result=_result("current"), problems=["1 pending migration(s): django_q.0001"])

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("post-check failed", str(outcome["error"]))
        self.assertIn("django_q.0001", str(outcome["error"]))
        outcome["mocks"]["apply_migrations_safely"].assert_not_called()
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_current_schema_with_pending_migrations_post_check_failure_fails_closed(self):
        outcome = self._run_apply(
            result=_result("current"),
            pending=["itambox_icecat.0001_initial"],
            problems=["1 pending migration(s): itambox_icecat.0001_initial"],
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("post-check failed", str(outcome["error"]))
        self.assertIn("itambox_icecat.0001_initial", str(outcome["error"]))
        outcome["mocks"]["apply_migrations_safely"].assert_called_once_with({"NAME": "itambox"})
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_current_schema_with_pending_migrations_migrate_failure_fails_closed(self):
        outcome = self._run_apply(
            result=_result("current"),
            pending=["itambox_icecat.0001_initial"],
            migrate_error=StartupMigrationError("migrate failed: DatabaseError: boom"),
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("migrate failed", str(outcome["error"]))
        outcome["mocks"]["apply_migrations_safely"].assert_called_once_with({"NAME": "itambox"})
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_pending_migration_check_database_error_fails_closed_before_ddl(self):
        outcome = self._run_apply(
            result=_result("current"),
            pending_error=DatabaseError("recorder unavailable"),
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("pending migration check failed: DatabaseError", str(outcome["error"]))
        outcome["mocks"]["apply_migrations_safely"].assert_not_called()
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_lock_timeout_skips_migration_and_closes_the_connection(self):
        outcome = self._run_apply(
            result=_result("current"),
            lock_error=StartupMigrationError("timed out waiting for the migration advisory lock"),
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("advisory lock", str(outcome["error"]))
        outcome["mocks"]["collect_preflight_result"].assert_not_called()
        outcome["mocks"]["apply_migrations_safely"].assert_not_called()
        outcome["mocks"]["release_advisory_lock"].assert_not_called()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_migrate_failure_fails_closed_and_releases_the_lock(self):
        outcome = self._run_apply(
            result=_result("fresh-database"),
            migrate_error=StartupMigrationError("migrate failed: DatabaseError: boom"),
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("migrate failed", str(outcome["error"]))
        outcome["mocks"]["release_advisory_lock"].assert_called_once()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_migrations_wrapper_maps_errors_to_a_safe_failure(self):
        with patch.object(startup, "run_migrate_command", side_effect=RuntimeError("boom hunter2")):
            with self.assertRaisesMessage(StartupMigrationError, "migrate failed: RuntimeError: boom [redacted]"):
                apply_migrations_safely({"PASSWORD": "hunter2"})

    def test_migrate_command_runs_non_interactively(self):
        with patch.object(startup, "call_command") as call:
            startup.run_migrate_command()
        call.assert_called_once_with("migrate", interactive=False)


class VerifyFlowTests(SimpleTestCase):
    def test_current_schema_passes_the_read_only_guard(self):
        connection_obj = FakeConnection()
        output = []
        with patch.object(startup, "wait_for_database", return_value=connection_obj):
            with patch.object(startup, "schema_readiness_problems", return_value=[]):
                startup._run_verify({"NAME": "itambox"}, 300.0, output.append)

        self.assertEqual(output, ["startup_migrate: [verify] schema is current and no migrations are pending"])
        self.assertEqual(connection_obj.closed, 1)

    def test_unready_schema_fails_closed_after_closing_the_connection(self):
        connection_obj = FakeConnection()
        with patch.object(startup, "wait_for_database", return_value=connection_obj):
            with patch.object(startup, "schema_readiness_problems", return_value=["state is upgrade-ready"]):
                with self.assertRaisesMessage(StartupMigrationError, "schema is not ready: state is upgrade-ready"):
                    startup._run_verify({"NAME": "itambox"}, 300.0, lambda _line: None)

        self.assertEqual(connection_obj.closed, 1)


class WaitFlowTests(SimpleTestCase):
    def _run_wait(self, *, ready_side_effect, lock_side_effect, timeout=20.0, grace=10.0):
        connection_obj = FakeConnection()
        clock = FakeClock()
        output = []
        with patch.object(startup, "wait_for_database", return_value=connection_obj):
            with patch.object(startup, "schema_is_ready", side_effect=list(ready_side_effect)):
                with patch.object(startup, "advisory_lock_held", side_effect=list(lock_side_effect)) as held:
                    with patch.object(startup, "WAIT_GRACE_SECONDS", grace):
                        try:
                            startup._run_wait(
                                {"NAME": "itambox"},
                                timeout,
                                output.append,
                                clock=clock,
                                sleep=clock.sleep,
                                rand=_low_rand,
                            )
                        except StartupMigrationError as exc:
                            return {
                                "error": exc,
                                "output": output,
                                "clock": clock,
                                "held": held,
                                "connection": connection_obj,
                            }
        return {"error": None, "output": output, "clock": clock, "held": held, "connection": connection_obj}

    def test_ready_schema_starts_the_worker_immediately(self):
        outcome = self._run_wait(ready_side_effect=[True], lock_side_effect=[])

        self.assertIsNone(outcome["error"])
        self.assertEqual(outcome["output"], ["startup_migrate: [wait] schema is current; starting the worker"])
        self.assertEqual(outcome["clock"].sleeps, [])
        outcome["held"].assert_not_called()
        self.assertEqual(outcome["connection"].closed, 1)

    def test_waits_while_migration_lock_is_held_until_schema_becomes_current(self):
        outcome = self._run_wait(
            ready_side_effect=[False, False, True],
            lock_side_effect=[True, True],
        )

        self.assertIsNone(outcome["error"])
        self.assertEqual(len(outcome["clock"].sleeps), 2)
        self.assertEqual(outcome["output"], ["startup_migrate: [wait] schema is current; starting the worker"])
        self.assertEqual(outcome["connection"].closed, 1)

    def test_timeout_while_lock_is_held_fails_closed(self):
        outcome = self._run_wait(
            ready_side_effect=[False] * 20,
            lock_side_effect=[True] * 20,
            timeout=0.5,
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("timed out after 0.5s waiting for the schema migration", str(outcome["error"]))
        self.assertEqual(outcome["clock"].now, 0.5)
        self.assertEqual(outcome["connection"].closed, 1)

    def test_free_lock_with_outdated_schema_fails_after_the_grace_period(self):
        outcome = self._run_wait(
            ready_side_effect=[False] * 20,
            lock_side_effect=[False] * 20,
            timeout=20.0,
            grace=0.5,
        )

        self.assertIsInstance(outcome["error"], StartupMigrationError)
        self.assertIn("no migration is running", str(outcome["error"]))
        self.assertIn("advisory lock is free", str(outcome["error"]))
        self.assertEqual(outcome["clock"].now, 0.5)
        self.assertEqual(outcome["connection"].closed, 1)

    def test_lock_taken_during_grace_extends_the_wait_until_ready(self):
        outcome = self._run_wait(
            ready_side_effect=[False, False, True],
            lock_side_effect=[False, True],
            timeout=20.0,
            grace=0.5,
        )

        self.assertIsNone(outcome["error"])
        self.assertEqual(outcome["output"], ["startup_migrate: [wait] schema is current; starting the worker"])
        self.assertEqual(outcome["clock"].sleeps, [0.25, 0.25])


class RunStartupMigrateDispatchTests(SimpleTestCase):
    def test_invalid_mode_is_rejected(self):
        with self.assertRaisesMessage(StartupMigrationError, "unsupported startup_migrate mode"):
            run_startup_migrate("bogus")

    def test_modes_dispatch_to_their_runner(self):
        for mode, runner_name in (("apply", "_run_apply"), ("wait", "_run_wait"), ("verify", "_run_verify")):
            with self.subTest(mode=mode):
                fake_connections = MagicMock()
                fake_connections.__getitem__.return_value.settings_dict = {"NAME": "itambox"}
                output = []
                with patch.object(startup, "connections", fake_connections):
                    with patch.object(startup, "lock_timeout_seconds", return_value=7.5):
                        with patch.object(startup, runner_name) as runner:
                            run_startup_migrate(mode, output=output.append)

                runner.assert_called_once_with({"NAME": "itambox"}, 7.5, output.append)

    def test_default_output_is_used_when_no_writer_is_supplied(self):
        fake_connections = MagicMock()
        fake_connections.__getitem__.return_value.settings_dict = {"NAME": "itambox"}
        with patch.object(startup, "connections", fake_connections):
            with patch.object(startup, "lock_timeout_seconds", return_value=1.0):
                with patch.object(startup, "_run_verify") as runner:
                    run_startup_migrate("verify")
        self.assertIs(runner.call_args.args[2], startup._default_output)

    def test_default_output_flushes_to_stdout(self):
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            startup._default_output("hello")
        self.assertEqual(buffer.getvalue(), "hello\n")


class StartupMigrateCommandTests(SimpleTestCase):
    def test_command_passes_mode_and_stdout_writer_to_the_runner(self):
        stdout = io.StringIO()
        with patch("core.management.commands.startup_migrate.run_startup_migrate") as runner:
            call_command("startup_migrate", mode="verify", stdout=stdout)

        runner.assert_called_once()
        mode = runner.call_args.args[0]
        writer = runner.call_args.kwargs["output"]
        self.assertEqual(mode, "verify")
        writer("line")
        self.assertEqual(stdout.getvalue(), "line\n")

    def test_startup_failure_becomes_a_command_error(self):
        with patch(
            "core.management.commands.startup_migrate.run_startup_migrate",
            side_effect=StartupMigrationError("refused: interrupted state"),
        ):
            with self.assertRaisesMessage(CommandError, "refused: interrupted state"):
                call_command("startup_migrate", mode="apply")

    def test_mode_is_required_and_validated(self):
        with self.assertRaises(CommandError):
            call_command("startup_migrate")
        with self.assertRaises(CommandError):
            call_command("startup_migrate", mode="bogus")


class StartupMigrationDatabaseIntegrationTests(TestCase):
    def test_preflight_reads_the_migrated_test_database_as_current(self):
        upgrade = collect_preflight_result("upgrade")
        postflight = collect_preflight_result("postflight")

        self.assertEqual(upgrade.state, "current")
        self.assertEqual(postflight.state, "current")
        self.assertEqual(pending_migration_ids(), [])

    def test_verify_mode_is_read_only_against_the_test_database(self):
        output = []
        recorder = MigrationRecorder(connection)
        before = recorder.applied_migrations()
        with CaptureQueriesContext(connection) as queries:
            run_startup_migrate("verify", output=output.append)
        after = recorder.applied_migrations()

        self.assertEqual(before, after)
        self.assertIn("schema is current", output[-1])
        statements = [query["sql"].lstrip().upper() for query in queries.captured_queries]
        self.assertTrue(statements)
        self.assertTrue(all(statement.startswith("SELECT") for statement in statements), statements)

    def test_apply_mode_skips_migrate_on_current_schema_and_releases_the_lock(self):
        output = []
        recorder = MigrationRecorder(connection)
        before = recorder.applied_migrations()

        run_startup_migrate("apply", output=output.append)

        after = recorder.applied_migrations()
        self.assertEqual(before, after)
        self.assertIn("schema is current; skipping migrate", output[0])
        self.assertEqual(output[-1], "startup_migrate: [apply] schema is current and no migrations are pending")
        probe = open_dedicated_connection(connection.settings_dict)
        try:
            self.assertFalse(advisory_lock_held(probe))
        finally:
            probe.close()

    def test_wait_mode_passes_immediately_on_a_current_schema(self):
        output = []
        run_startup_migrate("wait", output=output.append)
        self.assertEqual(output, ["startup_migrate: [wait] schema is current; starting the worker"])

    def test_advisory_lock_contention_is_detected_and_times_out(self):
        holder = open_dedicated_connection(connection.settings_dict)
        contender = open_dedicated_connection(connection.settings_dict)
        try:
            self.assertFalse(advisory_lock_held(contender))
            lock_sql = "SELECT pg_try_advisory_lock(%s, %s)"
            locked = holder.execute(lock_sql, (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE)).fetchone()[0]
            self.assertTrue(locked)
            self.assertTrue(advisory_lock_held(contender))
            with self.assertRaisesMessage(StartupMigrationError, "migration advisory lock"):
                acquire_advisory_lock(contender, 0.2)
            self.assertTrue(release_advisory_lock(holder))
            self.assertFalse(advisory_lock_held(contender))
            acquire_advisory_lock(contender, 0.5)
            self.assertTrue(advisory_lock_held(holder))
            self.assertTrue(release_advisory_lock(contender))
        finally:
            holder.close()
            contender.close()
