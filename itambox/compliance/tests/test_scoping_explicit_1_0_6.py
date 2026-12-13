"""Explicit scope boundaries for compliance views and API (role-based)."""

from django.test import TestCase
from django.urls import reverse
from model_bakery import baker
from rest_framework.test import APIClient

from assets.models import Asset, AssetRole, AssetType, Manufacturer, StatusLabel
from compliance.models import AuditSession, CustodyTemplate
from core.tests.mixins import TenantTestMixin
from organization.models import AssetHolder, Location, Site, Tenant


class ComplianceExplicitScopeTests(TenantTestMixin, TestCase):
    def setUp(self):
        self.setup_tenant_context(name="Scope A", slug="scope-a")
        self.tenant_role.permissions = [
            "compliance.view_custodytemplate",
            "compliance.add_auditsession",
            "compliance.view_auditsession",
            "compliance.add_assetaudit",
            "compliance.view_assetaudit",
        ]
        self.tenant_role.save(update_fields=["permissions"])
        self.other = Tenant.objects.create(name="Scope B", slug="scope-b")
        self.site = baker.make(Site, tenant=self.tenant, name="Scope A site")
        self.location = baker.make(Location, tenant=self.tenant, site=self.site, name="Scope A room")
        other_site = baker.make(Site, tenant=self.other, name="Scope B site")
        self.other_location = baker.make(Location, tenant=self.other, site=other_site, name="Scope B room")
        self.status = baker.make(StatusLabel, type=StatusLabel.TYPE_DEPLOYABLE, name="Scope deployable")
        self.asset_type = baker.make(
            AssetType, manufacturer=baker.make(Manufacturer, name="Scope mfr"), model="Scope model"
        )
        self.asset = baker.make(
            Asset,
            tenant=self.tenant,
            location=self.location,
            status=self.status,
            asset_type=self.asset_type,
            asset_role=baker.make(AssetRole, name="Scope role"),
            asset_tag="SCOPE-A-1",
        )
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def test_template_preview_never_uses_foreign_tenant_holder(self):
        AssetHolder.objects.create(
            first_name="Foreignleak", last_name="Holder", upn="foreignleak@example.com", tenant=self.other
        )
        own = AssetHolder.objects.create(
            first_name="Ownvisible", last_name="Holder", upn="ownvisible@example.com", tenant=self.tenant
        )
        template = baker.make(CustodyTemplate, tenant=self.tenant, name="Scope preview")
        response = self.client.get(reverse("compliance:custodytemplate_preview", kwargs={"pk": template.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Foreignleak")
        self.assertNotContains(response, "foreignleak@example.com")
        self.assertTrue(AssetHolder.objects.for_scope(self.scope()).filter(pk=own.pk).exists())

    def scope(self):
        from core.managers import Scope

        return Scope.current()

    def test_audit_observation_location_outside_scope_is_not_resolvable(self):
        session = AuditSession.objects.create(
            name="Scope session", tenant=self.tenant, location=None, status="active", created_by=self.tenant_user
        )
        api = APIClient()
        api.force_login(self.tenant_user)
        payload = {
            "session": session.pk,
            "asset_id": self.asset.pk,
            "location_id": self.other_location.pk,
            "status_id": self.status.pk,
            "verification_method": "manual",
        }
        foreign = api.post(reverse("api:compliance_api:assetaudit-list"), payload, format="json")
        missing = api.post(
            reverse("api:compliance_api:assetaudit-list"), {**payload, "location_id": 999999}, format="json"
        )
        self.assertEqual(foreign.status_code, missing.status_code)
        self.assertEqual(foreign.data["location_id"][0].code, missing.data["location_id"][0].code)
        self.assertEqual(foreign.data["location_id"][0].code, "does_not_exist")
