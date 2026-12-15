"""The demo seed runs end to end and produces the lifecycle records it promises."""

import copy
import io
import socket
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from assets.models import AssetDisposal, Warranty
from core.management.commands._seed.organizations import SeedOrganizationsMixin
from licenses.models import LicenseSeatAssignment

_ORIGINAL_ORG_SPEC = SeedOrganizationsMixin._org_spec


def _compact_org_spec(self):
    """Preserve the full tenant/group topology with compact headcounts for fast CI (#1157)."""
    orgs = copy.deepcopy(_ORIGINAL_ORG_SPEC(self))
    for org in orgs:
        for tenant in org["tenants"]:
            # Keep northwind-internal-it above the >8 pending-repair and >6 retired/disposal
            # thresholds in _seed_assets while shrinking the other tenants to a minimal slice.
            tenant["headcount"] = 9 if tenant["slug"] == "northwind-internal-it" else 2
    return orgs


def _compact_profiles():
    profiles = copy.deepcopy(SeedOrganizationsMixin.PROFILES)
    for profile in profiles.values():
        profile["shared"] = [(slug, 1) for slug, _count in profile["shared"][:2]]
    return profiles


class SeedDemoDatasetTests(TestCase):
    def test_full_seed_creates_lifecycle_and_licensing_data(self):
        # The seed creates webhook endpoints whose hosts are validated by DNS lookup; resolve
        # them to a public address so the run does not depend on network access.
        public = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))]
        with (
            patch("core.validators.socket.getaddrinfo", return_value=public),
            patch.object(SeedOrganizationsMixin, "_org_spec", _compact_org_spec),
            patch.object(SeedOrganizationsMixin, "PROFILES", _compact_profiles()),
        ):
            call_command("seed_data", force=True, stdout=io.StringIO(), stderr=io.StringIO())

        self.assertTrue(Warranty.objects.exists())
        self.assertTrue(AssetDisposal.objects.exists())
        self.assertTrue(LicenseSeatAssignment.objects.exists())
