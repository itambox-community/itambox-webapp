"""Fail-closed startup migration command for container entrypoints."""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from core.startup import STARTUP_MODES, StartupMigrationError, run_startup_migrate


class Command(BaseCommand):
    help = "Fail-closed startup migration runner: apply, wait, or verify schema readiness."

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            choices=STARTUP_MODES,
            required=True,
            help="apply: lock and migrate; wait: wait for readiness (worker); verify: read-only guard",
        )

    def handle(self, *args, **options):
        try:
            run_startup_migrate(options["mode"], output=self.stdout.write)
        except StartupMigrationError as exc:
            raise CommandError(str(exc)) from exc
