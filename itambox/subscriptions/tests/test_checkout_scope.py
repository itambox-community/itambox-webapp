"""Subscription checkout and owner/assigner choices honour the aggregate scope."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from assets.models import Asset, StatusLabel, Supplier
from core.managers import (
    Scope,
    set_current_all_accessible,
    set_current_membership,
    set_current_tenant,
    set_current_tenant_group,
)
from core.tests.mixins import grant
from itambox.middleware import _current_user
from organization.models import AssetHolder, Membership, Role, Tenant, TenantGroup
from subscriptions.api.serializers import _tenant_member_user_queryset
from subscriptions.models import Subscription, SubscriptionAssignment

User = get_user_model()


class SubscriptionCheckoutScopeTests(TestCase):
    def setUp(self):
        self.group = TenantGroup.objects.create(name="Sub Group", slug="sub-group")
        self.tenant_a = Tenant.objects.create(name="Sub A", slug="sub-a", group=self.group)
        self.tenant_b = Tenant.objects.create(name="Sub B", slug="sub-b", group=self.group)
        self.user = User.objects.create_user(username="sub_scope_user", password="password123")
        grant(
            self.user,
            self.tenant_a,
            Role.objects.create(
                tenant=self.tenant_a,
                name="Sub writer",
                permissions=["subscriptions.view_subscription", "subscriptions.change_subscription"],
            ),
        )
        grant(
            self.user,
            self.tenant_b,
            Role.objects.create(
                tenant=self.tenant_b, name="Sub reader", permissions=["subscriptions.view_subscription"]
            ),
        )
        status = StatusLabel.objects.create(name="Active", slug="sub-active", type="deployable")
        self.asset_a = Asset.objects.create(name="A1", asset_tag="SUB-A", status=status, tenant=self.tenant_a)
        self.holder_b = AssetHolder.objects.create(
            first_name="Bob", last_name="B", upn="bob@sub-b.example.com", tenant=self.tenant_b
        )
        self.sub_a = Subscription.objects.create(
            name="Sub A", supplier=Supplier.objects.create(name="Sup A", tenant=self.tenant_a), tenant=self.tenant_a
        )
        self.sub_b = Subscription.objects.create(
            name="Sub B", supplier=Supplier.objects.create(name="Sup B", tenant=self.tenant_b), tenant=self.tenant_b
        )

    def tearDown(self):
        set_current_tenant(None)
        set_current_tenant_group(None)
        set_current_all_accessible(False)
        set_current_membership(None)
        _current_user.set(None)

    def _activate(self, kind):
        self.client.force_login(self.user)
        session = self.client.session
        for key in ("active_tenant_id", "active_tenant_group_id", "active_all_accessible"):
            session.pop(key, None)
        if kind == "group":
            session["active_tenant_group_id"] = self.group.pk
        elif kind == "all":
            session["active_all_accessible"] = True
        else:
            session["active_tenant_id"] = kind.pk
        session.save()

    def _checkout(self, sub, **data):
        return self.client.post(reverse("subscriptions:subscription_checkout", kwargs={"pk": sub.pk}), data)

    def test_checkout_denied_on_read_only_tenant_in_aggregate_scopes(self):
        for kind in ("group", "all"):
            with self.subTest(scope=kind):
                self._activate(kind)
                response = self._checkout(self.sub_b, target_type="holder", assigned_holder=self.holder_b.pk)
                self.assertEqual(response.status_code, 403)
                self.assertFalse(SubscriptionAssignment.objects.filter(subscription=self.sub_b).exists())

    def test_checkout_succeeds_for_writable_tenant_in_aggregate_scopes(self):
        for kind in ("group", "all", self.tenant_a):
            with self.subTest(scope=getattr(kind, "slug", kind)):
                SubscriptionAssignment.objects.filter(subscription=self.sub_a).delete()
                self._activate(kind)
                response = self._checkout(self.sub_a, target_type="asset", asset=self.asset_a.pk)
                self.assertIn(response.status_code, (200, 204, 302))
                self.assertEqual(SubscriptionAssignment.objects.filter(subscription=self.sub_a).count(), 1)

    def test_checkout_never_stitches_a_foreign_tenant_target(self):
        # Writable in both tenants so the only remaining guard is target-tenant equality.
        Role.objects.filter(tenant=self.tenant_b).update(
            permissions=["subscriptions.view_subscription", "subscriptions.change_subscription"]
        )
        for kind in ("group", "all"):
            with self.subTest(scope=kind):
                self._activate(kind)
                self._checkout(self.sub_a, target_type="holder", assigned_holder=self.holder_b.pk)
                self.assertFalse(SubscriptionAssignment.objects.filter(subscription=self.sub_a).exists())

    def test_member_choices_follow_scope_and_active_membership(self):
        outsider = User.objects.create_user(username="sub_outsider", password="password123")
        inactive = User.objects.create_user(username="sub_inactive", password="password123")
        Membership.objects.create(user=inactive, tenant=self.tenant_a, is_active=False)
        other = Tenant.objects.create(name="Elsewhere", slug="sub-else")
        grant(outsider, other, Role.objects.create(tenant=other, name="x", permissions=[]))

        _current_user.set(self.user)
        for group_mode in (True, False):
            set_current_tenant(None)
            set_current_membership(None)
            set_current_tenant_group(self.group if group_mode else None)
            set_current_all_accessible(not group_mode)
            ids = set(_tenant_member_user_queryset().values_list("pk", flat=True))
            self.assertIn(self.user.pk, ids)
            self.assertNotIn(outsider.pk, ids)
            self.assertNotIn(inactive.pk, ids)
        self.assertEqual(Scope.current().kind, Scope.ALL_ACCESSIBLE)
