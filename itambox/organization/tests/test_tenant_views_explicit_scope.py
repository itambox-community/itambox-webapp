"""Tenant detail tabs resolve tenants inside the active scope."""

from django.test import TestCase
from django.urls import reverse

from core.tests.mixins import TenantTestMixin
from organization.models import Tenant


class TenantViewsExplicitScopeTests(TenantTestMixin, TestCase):
    def setUp(self):
        self.setup_tenant_context(name="Org Scope A", slug="org-scope-a")
        self.tenant_role.permissions = ["organization.view_membership", "organization.change_tenant"]
        self.tenant_role.save(update_fields=["permissions"])
        self.other = Tenant.objects.create(name="Org Scope B", slug="org-scope-b")
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def test_out_of_scope_tenant_is_indistinguishable_from_missing(self):
        for name in ("organization:tenant_access", "organization:tenant_managed_tenants_tab"):
            foreign = self.client.get(reverse(name, kwargs={"pk": self.other.pk}))
            missing = self.client.get(reverse(name, kwargs={"pk": 999999}))
            self.assertEqual(foreign.status_code, 404, name)
            self.assertEqual(missing.status_code, 404, name)

    def test_ldap_sync_out_of_scope_tenant_is_404(self):
        foreign = self.client.post(reverse("organization:tenant_ldap_sync", kwargs={"pk": self.other.pk}))
        missing = self.client.post(reverse("organization:tenant_ldap_sync", kwargs={"pk": 999999}))
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(missing.status_code, 404)

    def test_in_scope_tenant_access_tab_is_reachable(self):
        response = self.client.get(reverse("organization:tenant_access", kwargs={"pk": self.tenant.pk}))
        self.assertEqual(response.status_code, 200)
