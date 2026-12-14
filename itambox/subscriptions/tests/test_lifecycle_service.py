import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from assets.models import Supplier
from core.tests.mixins import grant
from extras.models import JournalEntry
from organization.models import AssetHolder, Role, Tenant, TenantGroup
from subscriptions import services
from subscriptions.models import Subscription, SubscriptionStatusChoices, SubscriptionTypeChoices

User = get_user_model()

PERMS = ["subscriptions.view_subscription", "subscriptions.change_subscription"]


class LifecycleParityMixin:
    def setUp(self):
        self.user = User.objects.create_user(username="lifecycle", password="pw", is_staff=True)
        self.tenant = Tenant.objects.create(
            name="LC Tenant", slug="lc-tenant", group=TenantGroup.objects.create(name="LC", slug="lc")
        )
        AssetHolder.objects.create(
            user=self.user, first_name="L", last_name="C", upn="lc", email="lc@example.com", tenant=self.tenant
        )
        grant(self.user, self.tenant, Role.objects.create(tenant=self.tenant, name="LC Role", permissions=PERMS))
        self.future_renewal_date = timezone.localdate() + datetime.timedelta(days=30)
        self.sub = Subscription.objects.create(
            name="Lifecycle Sub",
            supplier=Supplier.objects.create(name="LC Supplier", slug="lc-supplier"),
            type=SubscriptionTypeChoices.SAAS,
            status=SubscriptionStatusChoices.ACTIVE,
            renewal_date=self.future_renewal_date,
            renewal_cost="10.00",
            currency="EUR",
            tenant=self.tenant,
        )
        self.client.force_login(self.user)
        session = self.client.session
        session["active_tenant_id"] = self.tenant.pk
        session.save()

    def journal(self):
        return JournalEntry.objects.filter(model=ContentType.objects.get_for_model(Subscription), object_id=self.sub.pk)


class UiRestJournalParityTests(LifecycleParityMixin, TestCase):
    def _ui(self, name, data=None):
        return self.client.post(
            reverse(f"subscriptions:subscription_{name}", kwargs={"pk": self.sub.pk}),
            data or {},
            HTTP_HX_REQUEST="true",
        )

    def _api(self, name, data=None):
        etag = self.client.get(reverse("api:subscriptions_api:subscription-detail", kwargs={"pk": self.sub.pk}))["ETag"]
        response = self.client.post(
            reverse(f"api:subscriptions_api:subscription-{name}", kwargs={"pk": self.sub.pk}),
            data or {},
            format="json",
            HTTP_IF_MATCH=etag,
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def _comments(self):
        return list(self.journal().order_by("pk").values_list("comment", "user_id"))

    def _run(self, call):
        call("suspend")
        call("resume")
        call("renew", {"renewal_date": "2027-01-01", "renewal_cost": "12.00"})
        call("cancel", {"cancellation_date": "2027-02-02", "reason": "done"})
        return self._comments()

    def test_ui_and_rest_write_equivalent_entries(self):
        ui = self._run(self._ui)
        self.assertEqual(len(ui), 4)
        self.assertTrue(all(user == self.user.pk for _comment, user in ui))
        self.journal().delete()
        Subscription.objects.filter(pk=self.sub.pk).update(
            status=SubscriptionStatusChoices.ACTIVE,
            notes="",
            renewal_date=self.future_renewal_date,
            renewal_cost="10.00",
            cancellation_date=None,
        )
        from rest_framework.test import APIClient

        api_client = APIClient()
        api_client.force_login(self.user)
        session = api_client.session
        session["active_tenant_id"] = self.tenant.pk
        session.save()
        self.client = api_client
        rest = self._run(self._api)
        self.assertEqual(rest, ui)

    def test_idempotent_repeat_adds_no_entry(self):
        self._ui("suspend")
        self._ui("suspend")
        self.assertEqual(self.journal().count(), 1)
        self.assertEqual(self.journal().get().comment, "Suspended subscription.")


class ServiceTransactionTests(LifecycleParityMixin, TestCase):
    def test_journal_rolls_back_with_failed_mutation(self):
        with mock.patch.object(Subscription, "save", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                services.suspend(self.sub, user=self.user, queryset=Subscription.objects.all())
        self.assertEqual(self.journal().count(), 0)

    def test_rejected_transition_leaves_no_entry(self):
        Subscription.objects.filter(pk=self.sub.pk).update(status=SubscriptionStatusChoices.CANCELLED)
        with self.assertRaises(ValidationError):
            services.suspend(self.sub, user=self.user, queryset=Subscription.objects.all())
        self.assertEqual(self.journal().count(), 0)

    def test_noop_returns_unchanged(self):
        result = services.resume(self.sub, user=self.user, queryset=Subscription.objects.all())
        self.assertFalse(result.changed)
        self.assertEqual(self.journal().count(), 0)

    def test_expire_journals_when_past_due(self):
        Subscription.objects.filter(pk=self.sub.pk).update(
            renewal_date=timezone.localdate() - datetime.timedelta(days=1)
        )
        result = services.expire(self.sub, user=self.user, queryset=Subscription.objects.all())
        self.assertTrue(result.changed)
        self.assertEqual(self.journal().get().comment, "Expired subscription.")

    def test_expire_skips_when_renewal_is_in_future(self):
        result = services.expire(self.sub, user=self.user, queryset=Subscription.objects.all())
        self.assertFalse(result.changed)
        self.assertEqual(self.journal().count(), 0)

    def test_without_user_no_entry(self):
        services.suspend(self.sub, queryset=Subscription.objects.all())
        self.assertEqual(self.journal().count(), 0)


class RenewQueryCountTests(LifecycleParityMixin, TestCase):
    def test_rest_renew_selects_subscription_row_at_most_twice(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_login(self.user)
        session = client.session
        session["active_tenant_id"] = self.tenant.pk
        session.save()
        url = reverse("api:subscriptions_api:subscription-renew", kwargs={"pk": self.sub.pk})
        etag = client.get(reverse("api:subscriptions_api:subscription-detail", kwargs={"pk": self.sub.pk}))["ETag"]
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(url, {"renewal_date": "2028-01-01"}, format="json", HTTP_IF_MATCH=etag)
        self.assertEqual(response.status_code, 200, response.content)
        selects = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].lstrip().upper().startswith("SELECT") and 'FROM "subscriptions_subscription"' in q["sql"]
        ]
        for_update = [q for q in selects if "FOR UPDATE" in q.upper()]
        full_row_selects = [q for q in selects if '"subscriptions_subscription"."id",' in q]
        # Single FOR UPDATE lock (previously three) and at most two full-row reads
        # (get_object for permission/ETag + one locked read; previously five or more).
        self.assertEqual(len(for_update), 1, "\n".join(for_update))
        self.assertLessEqual(len(full_row_selects), 2, "\n".join(full_row_selects))
        self.assertEqual(self.journal().count(), 1)
