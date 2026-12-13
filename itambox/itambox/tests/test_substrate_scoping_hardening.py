"""Regression tests for substrate explicit scoping, recycle-bin guards, and anonymous view oracles."""

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase
from django.urls import reverse
from model_bakery import baker
from rest_framework import serializers as drf_serializers

from assets.models import Asset, AssetType, StatusLabel
from core.context import (
    set_current_all_accessible,
    set_current_tenant,
    set_current_tenant_group,
    set_current_user,
)
from core.job_access import visible_jobs_for_user
from core.models import Job
from core.tasks.context import TaskContext
from core.tests.mixins import TenantTestMixin, grant
from itambox.api.base import BaseModelSerializer
from itambox.api.serializers import GenericObjectSerializer
from itambox.views.generic.delete import summarize_blockers
from itambox.views.generic.related_objects import RelatedObjectProvider
from organization.models import Location, Role, Site, Tenant

User = get_user_model()

SUBSTRATE_PERMS = [
    "assets.view_asset",
    "assets.add_asset",
    "assets.change_asset",
    "assets.delete_asset",
    "organization.view_location",
    "organization.change_location",
    "organization.delete_location",
    "core.change_recyclebin",
    "core.delete_recyclebin",
]


class _NestedAssetSerializer(BaseModelSerializer):
    class Meta:
        model = Asset
        fields = ["id", "asset_tag", "name"]


class SubstrateScopingHardeningTests(TenantTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.tenant_a = Tenant.objects.create(name="Sub Alpha", slug="sub-sec-alpha")
        self.tenant_b = Tenant.objects.create(name="Sub Beta", slug="sub-sec-beta")

        self.user_a = User.objects.create_user(username="sub-sec-user-a", password="pw")
        self.role_a = Role.objects.create(tenant=self.tenant_a, name="Sub Op A", permissions=SUBSTRATE_PERMS)
        grant(self.user_a, self.tenant_a, self.role_a)

        self.deployable = baker.make(StatusLabel, name="Sub Deployable", type="deployable")
        self.site_a = baker.make(Site, name="Sub Site A", tenant=self.tenant_a)
        self.site_b = baker.make(Site, name="Sub Site B", tenant=self.tenant_b)
        self.loc_a = baker.make(Location, name="Sub Loc A", site=self.site_a, tenant=self.tenant_a)
        self.loc_b = baker.make(Location, name="Sub Loc B", site=self.site_b, tenant=self.tenant_b)
        self.asset_type = baker.make(AssetType, model="Sub Model")

        self.asset_a = baker.make(
            Asset,
            name="Alpha Secret Laptop",
            asset_tag="SUB-A-001",
            asset_type=self.asset_type,
            status=self.deployable,
            location=self.loc_a,
            tenant=self.tenant_a,
        )
        self.asset_b = baker.make(
            Asset,
            name="Beta Confidential Server",
            asset_tag="SUB-B-001",
            asset_type=self.asset_type,
            status=self.deployable,
            location=self.loc_b,
            tenant=self.tenant_b,
        )

    def test_summarize_blockers_does_not_disclose_foreign_tenant_names(self):
        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            lines = summarize_blockers({Asset: [self.asset_a.pk, self.asset_b.pk]})

        joined = " ".join(lines)
        self.assertIn("Alpha Secret Laptop", joined)
        self.assertNotIn("Beta Confidential Server", joined)
        self.assertNotIn("SUB-B-001", joined)
        self.assertIn("1 archived or outside your scope", joined)

    def test_related_object_provider_fallback_scopes_counts_to_active_tenant(self):
        # Force the fallback path (count_key=None) on AssetType -> assets reverse relation
        # to verify the fallback count never leaks rows from Tenant B.
        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            provider = RelatedObjectProvider(self.asset_type)
            provider._annotate = lambda _annotations: None
            rows = provider.build()

        asset_rows = [r for r in rows if "asset" in r["url"]]
        self.assertEqual(len(asset_rows), 1)
        self.assertEqual(asset_rows[0]["count"], 1)

    def test_anonymous_edit_and_delete_views_redirect_uniformly_without_pk_oracle(self):
        for route in ("assets:asset_update", "assets:asset_delete"):
            existing_res = self.client.get(reverse(route, kwargs={"pk": self.asset_a.pk}))
            missing_res = self.client.get(reverse(route, kwargs={"pk": 99999999}))
            self.assertEqual(existing_res.status_code, 302)
            self.assertEqual(missing_res.status_code, 302)
            self.assertIn("/accounts/login/", existing_res["Location"])
            self.assertIn("/accounts/login/", missing_res["Location"])

    def test_object_purge_view_refuses_live_rows_and_returns_404_cross_tenant(self):
        self.client_login_to_tenant(self.user_a, self.tenant_a)
        ct = ContentType.objects.get_for_model(Asset)

        # Live row in own tenant must NOT be hard-deleted via purge endpoint.
        live_url = reverse("object_purge", kwargs={"content_type_id": ct.pk, "object_id": self.asset_a.pk})
        res_live = self.client.post(live_url)
        self.assertEqual(res_live.status_code, 404)
        self.assertTrue(Asset.objects.filter(pk=self.asset_a.pk).exists())

        # Soft-deleted foreign-tenant row must return 404 (not 403 oracle) and survive.
        self.asset_b.delete()
        foreign_url = reverse("object_purge", kwargs={"content_type_id": ct.pk, "object_id": self.asset_b.pk})
        res_foreign = self.client.post(foreign_url)
        self.assertEqual(res_foreign.status_code, 404)
        self.assertTrue(Asset.all_objects.filter(pk=self.asset_b.pk).exists())

        # Bulk purge with foreign-tenant PK must not disclose skipped count.
        bulk_url = reverse("object_bulk_purge", kwargs={"content_type_id": ct.pk})
        res_bulk = self.client.post(bulk_url, {"pk": [self.asset_b.pk]}, follow=True)
        msgs = " ".join(str(m) for m in res_bulk.context["messages"])
        self.assertNotIn("Skipped 1", msgs)
        self.assertTrue(Asset.all_objects.filter(pk=self.asset_b.pk).exists())

    def test_nested_base_serializer_and_generic_object_serializer_enforce_scope(self):
        ct = ContentType.objects.get_for_model(Asset)
        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            nested = _NestedAssetSerializer(nested=True)
            with self.assertRaises((DjangoValidationError, drf_serializers.ValidationError)):
                nested.to_internal_value({"id": self.asset_b.pk})
            resolved = nested.to_internal_value({"id": self.asset_a.pk})
            self.assertEqual(resolved.pk, self.asset_a.pk)

            gfk_ser = GenericObjectSerializer()
            with self.assertRaises(drf_serializers.ValidationError):
                gfk_ser.to_internal_value({"object_type": f"{ct.app_label}.{ct.model}", "object_id": self.asset_b.pk})
            gfk_ok = gfk_ser.to_internal_value(
                {"object_type": f"{ct.app_label}.{ct.model}", "object_id": self.asset_a.pk}
            )
            self.assertEqual(gfk_ok.pk, self.asset_a.pk)

    def test_visible_jobs_for_user_fails_closed_when_scope_unbound(self):
        job_a = Job.objects.create(name="Alpha Job", tenant=self.tenant_a)
        Job.objects.create(name="Beta Job", tenant=self.tenant_b)

        # Unbound scope (no tenant, no group, all_accessible=False) must fail closed.
        set_current_user(self.user_a)
        set_current_tenant(None)
        set_current_tenant_group(None)
        set_current_all_accessible(False)
        self.assertEqual(visible_jobs_for_user(self.user_a).count(), 0)

        # Explicit all-accessible returns only user_a's tenant job.
        set_current_all_accessible(True)
        visible_pks = list(visible_jobs_for_user(self.user_a).values_list("pk", flat=True))
        self.assertEqual(visible_pks, [job_a.pk])

        # Contradictory scope (both tenant and all_accessible active) must fail closed.
        set_current_tenant(self.tenant_a)
        self.assertEqual(visible_jobs_for_user(self.user_a).count(), 0)

    def test_stale_content_type_returns_404_and_validation_error(self):
        stale_ct = ContentType.objects.create(app_label="assets", model="nonexistent_stale_model_106")
        self.client_login_to_tenant(self.user_a, self.tenant_a)
        res = self.client.post(reverse("object_restore", kwargs={"content_type_id": stale_ct.pk, "object_id": 1}))
        self.assertEqual(res.status_code, 404)

        gfk_ser = GenericObjectSerializer()
        with self.assertRaises(drf_serializers.ValidationError):
            gfk_ser.to_internal_value({"object_type": f"{stale_ct.app_label}.{stale_ct.model}", "object_id": 1})
