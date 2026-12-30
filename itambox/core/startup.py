"""Fail-closed startup migration orchestration for container entrypoints.

The container entrypoint delegates migration decisions to ``manage.py
startup_migrate`` so the behaviour is typed, unit-tested and identical across
standalone containers and Compose stacks:

* ``apply`` opens a dedicated PostgreSQL connection, acquires a deterministic
  session advisory lock, classifies the database through the published
  schema-generation preflight, runs ``migrate`` for a recognized upgrade
  origin, a fresh database, or pending migrations in other installed apps
  (compatible plugins), and verifies the result before the web server binds its
  port. A first-party ``current`` schema with an empty all-app migration plan
  skips ``migrate``.
* ``wait`` (used by the background worker) never runs DDL: it waits for the
  schema to become ready while a migration holds the lock and fails closed when
  the schema stays outdated without a running migration.
* ``verify`` (used by web containers with ``ITAMBOX_AUTO_MIGRATE=False``)
  performs the same read-only readiness check without taking the lock.
"""

from __future__ import annotations

import math
import os
import random
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import psycopg
from django.core.management import call_command
from django.db import Error as DjangoDatabaseError
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import ConnectionDoesNotExist
from psycopg.conninfo import make_conninfo

from core.migration_preflight import (
    PreflightResult,
    application_tables_present,
    classify_applied_migrations,
    load_manifest,
    manifest_invalid_result,
    recorder_unavailable_result,
)

STARTUP_MODES = ("apply", "wait", "verify")
ADVISORY_LOCK_KEY = 1230258509
ADVISORY_LOCK_NAMESPACE = 1
ADVISORY_LOCK_SQL = "SELECT pg_try_advisory_lock(%s, %s)"
ADVISORY_UNLOCK_SQL = "SELECT pg_advisory_unlock(%s, %s)"
ADVISORY_LOCK_HELD_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "AND classid = %s::oid AND objid = %s::oid AND objsubid = 2 AND granted)"
)
DATABASE_REACHABILITY_SQL = "SELECT 1"
APPLICATION_NAME = "itambox-startup-migrate"
DEFAULT_LOCK_TIMEOUT_SECONDS = 300.0
WAIT_GRACE_SECONDS = 10.0
LOCK_POLL_MIN_SECONDS = 0.25
LOCK_POLL_MAX_SECONDS = 1.0
CONNECT_TIMEOUT_SECONDS = 5.0
FRESH_DATABASE_BANNER = (
    "======================================================================\n"
    "startup_migrate: FRESH DATABASE DETECTED - initializing a new schema.\n"
    "No django_migrations rows and no ITAMbox application tables exist.\n"
    "If this is an existing deployment, STOP now: the database volume may be\n"
    "empty or misconfigured (for example after a PostgreSQL major upgrade).\n"
    "======================================================================"
)
_LOCK_TIMEOUT_ERROR = "ITAMBOX_MIGRATE_LOCK_TIMEOUT must be a positive number of seconds"
_RETRYABLE_SQLSTATES = frozenset({"57P01", "57P02", "57P03"})
_PERMANENT_CONNECTION_ERROR_TOKENS = (
    "ssl",
    "tls",
    "certificate",
    "password authentication failed",
    "authentication failed",
    "no pg_hba.conf entry",
    "does not exist",
    "permission denied",
    "invalid",
)


class StartupMigrationError(RuntimeError):
    """A fail-closed startup failure with an operator-safe diagnostic."""


def parse_lock_timeout(raw: str | None) -> float:
    """Parse ``ITAMBOX_MIGRATE_LOCK_TIMEOUT``; unset or blank uses the 300 s default."""
    if raw is None or not raw.strip():
        return DEFAULT_LOCK_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise StartupMigrationError(_LOCK_TIMEOUT_ERROR) from exc
    if not math.isfinite(value) or value <= 0:
        raise StartupMigrationError(_LOCK_TIMEOUT_ERROR)
    return value


def lock_timeout_seconds() -> float:
    """Return the configured startup migration timeout in seconds."""
    return parse_lock_timeout(os.environ.get("ITAMBOX_MIGRATE_LOCK_TIMEOUT"))


def safe_error_message(exc: BaseException, settings_dict: Mapping[str, Any]) -> str:
    """Render an exception without leaking a configured database password."""
    message = (str(exc).strip().splitlines() or [""])[0]
    password = str(settings_dict.get("PASSWORD") or "")
    if password and password in message:
        message = message.replace(password, "[redacted]")
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def is_retryable_connection_error(exc: BaseException) -> bool:
    """Classify connection failures: transient startup errors retry, auth/TLS do not."""
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate is not None:
        return sqlstate in _RETRYABLE_SQLSTATES
    if isinstance(exc, psycopg.OperationalError):
        message = str(exc).lower()
        return not any(token in message for token in _PERMANENT_CONNECTION_ERROR_TOKENS)
    return False


def _connection_conninfo(settings_dict: Mapping[str, Any], *, connect_timeout: float) -> str:
    options = settings_dict.get("OPTIONS")
    params: dict[str, str] = {
        "application_name": APPLICATION_NAME,
        "connect_timeout": str(max(1, math.ceil(connect_timeout))),
    }
    for conninfo_key, settings_key in (
        ("dbname", "NAME"),
        ("user", "USER"),
        ("password", "PASSWORD"),
        ("host", "HOST"),
        ("port", "PORT"),
    ):
        value = settings_dict.get(settings_key)
        if value not in (None, ""):
            params[conninfo_key] = str(value)
    if isinstance(options, Mapping) and options.get("sslmode"):
        params["sslmode"] = str(options["sslmode"])
    return make_conninfo(**params)


def open_dedicated_connection(
    settings_dict: Mapping[str, Any],
    *,
    connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
) -> psycopg.Connection:
    """Open the migration connection independently of the Django ORM pool."""
    conninfo = _connection_conninfo(settings_dict, connect_timeout=connect_timeout)
    return psycopg.connect(
        conninfo,
        autocommit=True,
        keepalives=1,
        keepalives_idle=10,
        keepalives_interval=5,
        keepalives_count=3,
    )


def _poll_delay(remaining: float, rand: Callable[[float, float], float]) -> float:
    return max(0.0, min(remaining, rand(LOCK_POLL_MIN_SECONDS, LOCK_POLL_MAX_SECONDS)))


def _connect_and_probe(
    open_connection: Callable[..., Any],
    settings_dict: Mapping[str, Any],
    connect_timeout: float,
) -> Any:
    connection = open_connection(settings_dict, connect_timeout=connect_timeout)
    try:
        row = connection.execute(DATABASE_REACHABILITY_SQL).fetchone()
        if row != (1,):
            raise StartupMigrationError("database reachability probe returned an unexpected result")
    # broad except: cleanup-reraise: release the probe connection before propagating any failure
    except Exception:
        connection.close()
        raise
    return connection


def wait_for_database(
    settings_dict: Mapping[str, Any],
    timeout: float,
    *,
    open_connection: Callable[..., Any] = open_dedicated_connection,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> Any:
    """Wait up to ``timeout`` for a reachable database; auth/TLS failures abort at once."""
    deadline = clock() + timeout
    while True:
        remaining = deadline - clock()
        try:
            return _connect_and_probe(
                open_connection,
                settings_dict,
                max(1.0, min(CONNECT_TIMEOUT_SECONDS, remaining)),
            )
        except StartupMigrationError:
            raise
        # broad except: boundary-isolation: connection drivers raise transport-specific errors classified here
        except Exception as exc:
            if not is_retryable_connection_error(exc):
                raise StartupMigrationError(
                    f"database connection failed: {safe_error_message(exc, settings_dict)}"
                ) from exc
            remaining = deadline - clock()
            if remaining <= 0:
                raise StartupMigrationError(
                    f"database not reachable within {timeout:g}s: {safe_error_message(exc, settings_dict)}"
                ) from exc
            sleep(_poll_delay(remaining, rand))


def acquire_advisory_lock(
    connection: Any,
    timeout: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> None:
    """Poll the deterministic session advisory lock until timeout, then fail closed."""
    deadline = clock() + timeout
    while True:
        row = connection.execute(ADVISORY_LOCK_SQL, (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE)).fetchone()
        if row and row[0]:
            return
        remaining = deadline - clock()
        if remaining <= 0:
            raise StartupMigrationError(f"timed out after {timeout:g}s waiting for the migration advisory lock")
        sleep(_poll_delay(remaining, rand))


def release_advisory_lock(connection: Any) -> bool:
    """Release the session advisory lock explicitly; closing the connection backs this up."""
    try:
        row = connection.execute(ADVISORY_UNLOCK_SQL, (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE)).fetchone()
    except psycopg.Error:
        return False
    return bool(row and row[0])


def advisory_lock_held(connection: Any) -> bool:
    """Return whether any session currently holds the startup migration lock."""
    row = connection.execute(
        ADVISORY_LOCK_HELD_SQL,
        (ADVISORY_LOCK_KEY, ADVISORY_LOCK_NAMESPACE),
    ).fetchone()
    return bool(row and row[0])


def close_connection(connection: Any) -> None:
    connection.close()


def collect_preflight_result(mode: str = "upgrade") -> PreflightResult:
    """Classify the database through the published schema-generation preflight."""
    try:
        manifest = load_manifest()
    except ValueError:
        return manifest_invalid_result(mode)
    try:
        connection = connections["default"]
        recorder = MigrationRecorder(connection)
        applied_ids: set[str] = set()
        if recorder.has_table():
            applied_ids = {f"{app_label}.{name}" for app_label, name in recorder.applied_migrations()}
        first_party_apps = set(manifest["first_party_apps"])
        has_first_party_rows = any(item.split(".", 1)[0] in first_party_apps for item in applied_ids)
        populated = False
        if not has_first_party_rows:
            with connection.cursor() as cursor:
                table_names = connection.introspection.table_names(cursor)
            populated = application_tables_present(table_names, manifest)
        return classify_applied_migrations(applied_ids, manifest, mode, application_tables_present=populated)
    except ValueError:
        return manifest_invalid_result(mode)
    except (ConnectionDoesNotExist, DjangoDatabaseError):
        return recorder_unavailable_result(mode)


def pending_migration_ids() -> list[str]:
    """Return every pending migration across all installed apps, including plugins."""
    executor = MigrationExecutor(connections["default"])
    leaf_nodes = executor.loader.graph.leaf_nodes()
    return [f"{migration.app_label}.{migration.name}" for migration, _ in executor.migration_plan(leaf_nodes)]


def format_pending_migrations(pending: Sequence[str], limit: int = 10) -> str:
    """Render a bounded pending-migration list for container logs."""
    shown = ", ".join(pending[:limit])
    if len(pending) > limit:
        shown += f" (+{len(pending) - limit} more)"
    return shown


def pending_migration_ids_or_fail() -> list[str]:
    """Return the all-app pending plan or raise a fail-closed startup error on database failures."""
    try:
        return pending_migration_ids()
    except (ConnectionDoesNotExist, DjangoDatabaseError) as exc:
        raise StartupMigrationError(f"pending migration check failed: {type(exc).__name__}") from exc


def schema_readiness_problems() -> list[str]:
    """Return every reason the database is not ready for app/worker traffic."""
    result = collect_preflight_result("postflight")
    problems: list[str] = []
    if result.state != "current":
        problems.append(f"migration preflight state is {result.state} ({result.reason_code}): {result.remediation}")
    try:
        pending = pending_migration_ids_or_fail()
    except StartupMigrationError as exc:
        problems.append(str(exc))
    else:
        if pending:
            problems.append(f"{len(pending)} pending migration(s): {format_pending_migrations(pending)}")
    return problems


def schema_is_ready() -> bool:
    """Cheap polling probe: preflight current and zero pending migrations across all apps."""
    if collect_preflight_result("postflight").state != "current":
        return False
    return not pending_migration_ids()


def run_migrate_command() -> None:
    call_command("migrate", interactive=False)


def apply_migrations_safely(settings_dict: Mapping[str, Any]) -> None:
    try:
        run_migrate_command()
    # broad except: boundary-isolation: migration code may raise arbitrary application errors; all fail closed
    except Exception as exc:
        raise StartupMigrationError(f"migrate failed: {safe_error_message(exc, settings_dict)}") from exc


def _run_verify(
    settings_dict: Mapping[str, Any],
    timeout: float,
    write: Callable[[str], None],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> None:
    connection = wait_for_database(settings_dict, timeout, clock=clock, sleep=sleep, rand=rand)
    try:
        problems = schema_readiness_problems()
    finally:
        close_connection(connection)
    if problems:
        raise StartupMigrationError("schema is not ready: " + "; ".join(problems))
    write("startup_migrate: [verify] schema is current and no migrations are pending")


def _run_apply(
    settings_dict: Mapping[str, Any],
    timeout: float,
    write: Callable[[str], None],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> None:
    connection = wait_for_database(settings_dict, timeout, clock=clock, sleep=sleep, rand=rand)
    lock_acquired = False
    try:
        acquire_advisory_lock(connection, timeout, clock=clock, sleep=sleep, rand=rand)
        lock_acquired = True
        result = collect_preflight_result("upgrade")
        if result.state == "current":
            pending = pending_migration_ids_or_fail()
            if pending:
                write(
                    "startup_migrate: [apply] schema is current but "
                    f"{len(pending)} migration(s) are pending across installed apps: "
                    f"{format_pending_migrations(pending)}; applying migrations"
                )
                apply_migrations_safely(settings_dict)
            else:
                write("startup_migrate: [apply] schema is current; skipping migrate")
        elif result.state == "fresh-database":
            write(FRESH_DATABASE_BANNER)
            apply_migrations_safely(settings_dict)
        elif result.state == "upgrade-ready":
            write(
                "startup_migrate: [apply] upgrade-ready from schema generation "
                f"{result.recognized_origin}: {len(result.pending_ids)} pending migration(s): "
                f"{format_pending_migrations(result.pending_ids)}"
            )
            apply_migrations_safely(settings_dict)
        else:
            raise StartupMigrationError(
                f"startup migration refused for database state {result.state} "
                f"({result.reason_code}): {result.remediation}"
            )
        problems = schema_readiness_problems()
        if problems:
            raise StartupMigrationError("startup migration post-check failed: " + "; ".join(problems))
        write("startup_migrate: [apply] schema is current and no migrations are pending")
    finally:
        if lock_acquired:
            release_advisory_lock(connection)
        close_connection(connection)


def _run_wait(
    settings_dict: Mapping[str, Any],
    timeout: float,
    write: Callable[[str], None],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> None:
    connection = wait_for_database(settings_dict, timeout, clock=clock, sleep=sleep, rand=rand)
    try:
        deadline = clock() + timeout
        grace_deadline: float | None = None
        while True:
            if schema_is_ready():
                write("startup_migrate: [wait] schema is current; starting the worker")
                return
            now = clock()
            if advisory_lock_held(connection):
                grace_deadline = None
                if now >= deadline:
                    raise StartupMigrationError(
                        f"timed out after {timeout:g}s waiting for the schema migration to finish"
                    )
                wait_until = deadline
            else:
                if grace_deadline is None:
                    grace_deadline = min(now + WAIT_GRACE_SECONDS, deadline)
                if now >= grace_deadline:
                    raise StartupMigrationError(
                        "the schema is not current and no migration is running "
                        "(the advisory lock is free); refusing to start the worker"
                    )
                wait_until = grace_deadline
            sleep(max(0.0, min(wait_until - now, rand(LOCK_POLL_MIN_SECONDS, LOCK_POLL_MAX_SECONDS))))
    finally:
        close_connection(connection)


def _default_output(message: str) -> None:
    print(message, flush=True)


def run_startup_migrate(mode: str, *, output: Callable[[str], None] | None = None) -> None:
    """Run one startup migration mode, raising ``StartupMigrationError`` on any failure."""
    if mode not in STARTUP_MODES:
        raise StartupMigrationError(f"unsupported startup_migrate mode: {mode!r}")
    write = output if output is not None else _default_output
    timeout = lock_timeout_seconds()
    settings_dict = connections["default"].settings_dict
    if mode == "apply":
        _run_apply(settings_dict, timeout, write)
    elif mode == "wait":
        _run_wait(settings_dict, timeout, write)
    else:
        _run_verify(settings_dict, timeout, write)
