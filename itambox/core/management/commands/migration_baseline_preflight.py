"""Check whether the database is at a recognized published 1.x schema generation."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import Error, connections
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import ConnectionDoesNotExist

from core.migration_preflight import (
    application_tables_present,
    classify_applied_migrations,
    format_table,
    load_manifest,
    manifest_invalid_result,
    recorder_unavailable_result,
)


def _application_tables_present(connection, manifest):
    with connection.cursor() as cursor:
        table_names = connection.introspection.table_names(cursor)
    return application_tables_present(table_names, manifest)


class Command(BaseCommand):
    help = "Read-only, fail-closed migration schema generation preflight."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default", help="Django database alias (default: default)")
        parser.add_argument(
            "--mode",
            choices=("upgrade", "postflight"),
            default="upgrade",
            help="Preflight mode: upgrade permits valid pending work, postflight requires current (default: upgrade)",
        )
        parser.add_argument(
            "--format",
            choices=("table", "json"),
            default="table",
            help="Output format (default: table)",
        )

    def handle(self, *args, **options):
        result = self._classify(options["database"], options["mode"])
        if options["format"] == "json":
            self.stdout.write(json.dumps(result.as_dict(), indent=2, sort_keys=True))
        else:
            self.stdout.write(format_table(result))
        if result.exit_code:
            raise CommandError(f"{result.reason_code}: {result.remediation}")
        return None

    @staticmethod
    def _classify(database, mode):
        try:
            manifest = load_manifest()
        except ValueError:
            return manifest_invalid_result(mode)
        try:
            connection = connections[database]
            recorder = MigrationRecorder(connection)
            applied_ids = set()
            if recorder.has_table():
                applied_ids = {
                    f"{app_label}.{migration_name}" for app_label, migration_name in recorder.applied_migrations()
                }
            first_party_apps = set(manifest["first_party_apps"])
            has_first_party_rows = any(item.split(".", 1)[0] in first_party_apps for item in applied_ids)
            populated = _application_tables_present(connection, manifest) if not has_first_party_rows else False
            return classify_applied_migrations(
                applied_ids,
                manifest,
                mode,
                application_tables_present=populated,
            )
        except ValueError:
            return manifest_invalid_result(mode)
        except (ConnectionDoesNotExist, Error):
            return recorder_unavailable_result(mode)
