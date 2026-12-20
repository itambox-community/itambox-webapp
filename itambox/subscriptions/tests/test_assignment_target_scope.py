from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db.models import QuerySet
from django.test import TestCase
from django.urls import reverse
from rest_framework.exceptions import ValidationError as DRFValidationError

from assets.models import Asset, Manufacturer, StatusLabel, Supplier
from core.context import set_current_all_accessible, set_current_tenant_group, set_current_user
from core.managers import Scope, allowed_tenant_ids_for_scope, instance_tenant, set_current_tenant
from core.tests.mixins import grant
from extras.models import Tag
from inventory.models import KitItem
from itambox.api.fields import (
    _scoped_gfk_target_queryset,
    validate_gfk_content_type_limit,
    validate_gfk_target_tenant,
)
from organization.models import Contact, ContactAssignment, ContactRole, Role, Tenant, TenantGroup, TenantResourceGrant
from software.models import InstalledSoftware, Software
from subscriptions.api.serializers import SubscriptionAssignmentSerializer
from subscriptions.forms import SubscriptionAssignmentForm, resolve_assignment_target
from subscriptions.models import Subscription, SubscriptionAssignment

User = get_user_model()


class SubscriptionAssignmentTargetScopeTests(TestCase):
    """The assignment create view resolves and authorizes the target in scope (#996)."""

    def setUp(self):
        self.tenant_a = Tenant.objects.create(name="Tenant A", slug="scope-a")
        self.tenant_b = Tenant.objects.create(name="Tenant B", slug="scope-b")
        self.user_a = User.objects.create_user(username="scope_user_a", password="password123")
        role = Role.objects.create(
            tenant=self.tenant_a, name="Assigner", permissions=["subscriptions.add_subscriptionassignment"]
        )
        grant(self.user_a, self.tenant_a, role)

        status = StatusLabel.objects.create(name="Active", slug="active-scope", type="deployable")
        self.asset_a = Asset.objects.create(name="Asset A", asset_tag="SCOPE-A", status=status, tenant=self.tenant_a)
        self.asset_b = Asset.objects.create(name="Asset B", asset_tag="SCOPE-B", status=status, tenant=self.tenant_b)
        supplier_a = Supplier.objects.create(name="Supplier A", tenant=self.tenant_a)
        self.sub_a = Subscription.objects.create(name="Sub A", supplier=supplier_a, tenant=self.tenant_a)
        self.sub_global = Subscription.objects.create(
            name="Sub Global", supplier=Supplier.objects.create(name="Supplier G", tenant=None), tenant=None
        )

        self.ct = ContentType.objects.get_for_model(Asset)
        self.url = reverse("subscriptions:subscriptionassignment_create")
        self.client.force_login(self.user_a)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()

    def _query(self, asset):
        return "?content_type=%s&object_id=%s" % (self.ct.pk, asset.pk)

    def test_get_foreign_target_is_404_and_does_not_disclose(self):
        response = self.client.get(self.url + self._query(self.asset_b))
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "Asset B", status_code=404)

    def test_post_foreign_target_is_404_for_global_subscription(self):
        response = self.client.post(self.url + self._query(self.asset_b), {"subscription": self.sub_global.pk})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_b.pk).exists())

    def test_get_same_tenant_target_renders(self):
        response = self.client.get(self.url + self._query(self.asset_a))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Asset A")

    def test_post_same_tenant_target_assigns_subscription(self):
        response = self.client.post(self.url + self._query(self.asset_a), {"subscription": self.sub_a.pk})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            SubscriptionAssignment.objects.filter(subscription=self.sub_a, object_id=self.asset_a.pk).exists()
        )

    def test_form_rejects_foreign_target_and_save_time_revalidation(self):
        set_current_tenant(self.tenant_a)
        self.addCleanup(set_current_tenant, None)
        form = SubscriptionAssignmentForm(
            {"subscription": self.sub_global.pk}, content_type=self.ct, object_id=self.asset_b.pk
        )
        self.assertFalse(form.is_valid())
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_b.pk).exists())

    def test_unsupported_content_type_is_404(self):
        ct = ContentType.objects.get_for_model(Subscription)
        response = self.client.get(self.url + "?content_type=%s&object_id=%s" % (ct.pk, self.sub_a.pk))
        self.assertEqual(response.status_code, 404)

    def test_resolver_rejects_missing_model_class_and_unsupported_model(self):
        ghost = ContentType.objects.create(app_label="ghost_app", model="ghostmodel")
        subscription_ct = ContentType.objects.get_for_model(Subscription)
        set_current_tenant(self.tenant_a)
        self.addCleanup(set_current_tenant, None)
        self.assertIsNone(resolve_assignment_target(None, self.asset_a.pk))
        self.assertIsNone(resolve_assignment_target(ghost, 1))
        self.assertIsNone(resolve_assignment_target(subscription_ct, self.sub_a.pk))
        self.assertIsNone(resolve_assignment_target(self.ct, "not-a-number"))
        self.assertEqual(resolve_assignment_target(self.ct, self.asset_a.pk), self.asset_a)

    def test_content_type_without_model_class_is_404(self):
        ghost = ContentType.objects.create(app_label="ghost_app", model="ghostmodel")
        response = self.client.get(self.url + "?content_type=%s&object_id=1" % ghost.pk)
        self.assertEqual(response.status_code, 404)

    def test_form_with_unresolvable_target_offers_no_subscription(self):
        set_current_tenant(self.tenant_a)
        self.addCleanup(set_current_tenant, None)
        form = SubscriptionAssignmentForm(
            {"subscription": self.sub_a.pk},
            content_type=ContentType.objects.get_for_model(Subscription),
            object_id=self.sub_a.pk,
        )
        self.assertIsNone(form.target_obj)
        self.assertFalse(form.fields["subscription"].queryset.exists())
        self.assertFalse(form.is_valid())

    def _valid_form(self, subscription):
        set_current_tenant(self.tenant_a)
        self.addCleanup(set_current_tenant, None)
        form = SubscriptionAssignmentForm(
            {"subscription": subscription.pk}, content_type=self.ct, object_id=self.asset_a.pk
        )
        self.assertTrue(form.is_valid(), form.errors)
        return form

    def test_save_revalidates_target_that_no_longer_resolves(self):
        form = self._valid_form(self.sub_a)
        with mock.patch("subscriptions.forms.resolve_assignment_target", return_value=None):
            with self.assertRaises(ValidationError):
                form.save()
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_a.pk).exists())

    def test_save_rejects_subscription_of_another_tenant(self):
        supplier_b = Supplier.objects.create(name="Supplier B", tenant=self.tenant_b)
        sub_b = Subscription.objects.create(name="Sub B", supplier=supplier_b, tenant=self.tenant_b)
        form = self._valid_form(self.sub_a)
        form.instance.subscription = sub_b
        with self.assertRaises(ValidationError):
            form.save()
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_a.pk).exists())

    def test_global_subscription_cannot_be_forced_onto_tenant_target(self):
        form = self._valid_form(self.sub_a)
        form.instance.subscription = self.sub_global
        with self.assertRaises(ValidationError):
            form.save()
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_a.pk).exists())

    def test_object_level_permission_denied_for_target_of_other_tenant(self):
        # The user holds the add permission in tenant A only; a target of tenant B
        # that slipped past resolution is refused by the object-level check.
        with mock.patch("subscriptions.forms.resolve_assignment_target", return_value=self.asset_b):
            response = self.client.post(self.url + self._query(self.asset_b), {"subscription": self.sub_global.pk})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(SubscriptionAssignment.objects.filter(object_id=self.asset_b.pk).exists())


class SubscriptionAssignmentSerializerTargetScopeTests(TestCase):
    """The REST serializer must validate the GFK target through the active scope."""

    def setUp(self):
        self.group = TenantGroup.objects.create(name="SAS Group", slug="sas-group")
        self.other_group = TenantGroup.objects.create(name="SAS Other Group", slug="sas-other-group")
        self.tenant_a = Tenant.objects.create(name="SAS Tenant A", slug="sas-a", group=self.group)
        self.tenant_b = Tenant.objects.create(name="SAS Tenant B", slug="sas-b", group=self.group)
        self.tenant_c = Tenant.objects.create(name="SAS Tenant C", slug="sas-c", group=self.other_group)

        self.user = User.objects.create_user(username="sas_user", password="pw")
        self.user_a_only = User.objects.create_user(username="sas_user_a", password="pw")
        permissions = ["subscriptions.add_subscriptionassignment"]
        role_a = Role.objects.create(tenant=self.tenant_a, name="SAS Role A", permissions=permissions)
        role_b = Role.objects.create(tenant=self.tenant_b, name="SAS Role B", permissions=permissions)
        role_c = Role.objects.create(tenant=self.tenant_c, name="SAS Role C", permissions=permissions)
        grant(self.user, self.tenant_a, role_a)
        grant(self.user, self.tenant_b, role_b)
        grant(self.user, self.tenant_c, role_c)
        grant(self.user_a_only, self.tenant_a, role_a)

        status = StatusLabel.objects.create(name="SAS Active", slug="sas-active", type="deployable")
        self.asset_a = Asset.objects.create(name="SAS Asset A", asset_tag="SAS-A", status=status, tenant=self.tenant_a)
        self.asset_b = Asset.objects.create(name="SAS Asset B", asset_tag="SAS-B", status=status, tenant=self.tenant_b)
        self.asset_c = Asset.objects.create(name="SAS Asset C", asset_tag="SAS-C", status=status, tenant=self.tenant_c)

        self.supplier_a = Supplier.objects.create(name="SAS Supplier A", tenant=self.tenant_a)
        self.sub_a = Subscription.objects.create(name="SAS Sub A", supplier=self.supplier_a, tenant=self.tenant_a)
        self.asset_ct = ContentType.objects.get_for_model(Asset)

        manufacturer = Manufacturer.objects.create(name="SAS Mfr", slug="sas-mfr")
        self.installed_b = InstalledSoftware.objects.create(
            asset=self.asset_b,
            software=Software.objects.create(name="SAS Software B", manufacturer=manufacturer, tenant=self.tenant_b),
        )

        self.addCleanup(set_current_user, None)
        self.addCleanup(set_current_tenant, None)
        self.addCleanup(set_current_tenant_group, None)
        self.addCleanup(set_current_all_accessible, False)

    def _activate(self, *, tenant=None, group=None, all_accessible=False, user=None):
        set_current_tenant(tenant)
        set_current_tenant_group(group)
        set_current_all_accessible(all_accessible)
        set_current_user(user or self.user)

    def _data(self, *, object_id, content_type=None):
        return {
            "subscription_id": self.sub_a.pk,
            "content_type": (content_type or self.asset_ct).pk,
            "object_id": object_id,
        }

    def test_single_tenant_own_target_is_valid(self):
        self._activate(tenant=self.tenant_a)
        serializer = SubscriptionAssignmentSerializer(data=self._data(object_id=self.asset_a.pk))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_single_tenant_foreign_target_is_invalid(self):
        self._activate(tenant=self.tenant_a)
        serializer = SubscriptionAssignmentSerializer(data=self._data(object_id=self.asset_b.pk))
        self.assertFalse(serializer.is_valid())
        self.assertIn("tenant", str(serializer.errors).lower())

    def test_group_scope_rejects_target_outside_group(self):
        self._activate(group=self.group)
        serializer = SubscriptionAssignmentSerializer(data=self._data(object_id=self.asset_c.pk))
        self.assertFalse(serializer.is_valid())
        self.assertIn("tenant", str(serializer.errors).lower())

    def test_group_scope_rejects_target_not_owned_by_subscription_tenant(self):
        self._activate(group=self.group)
        serializer = SubscriptionAssignmentSerializer(data=self._data(object_id=self.asset_b.pk))
        self.assertFalse(serializer.is_valid())
        self.assertIn("subscription tenant", str(serializer.errors).lower())

    def test_all_accessible_scope_rejects_inaccessible_tenant_target(self):
        self._activate(all_accessible=True, user=self.user_a_only)
        serializer = SubscriptionAssignmentSerializer(data=self._data(object_id=self.asset_b.pk))
        self.assertFalse(serializer.is_valid())
        self.assertIn("tenant", str(serializer.errors).lower())

    def test_validation_uses_scoped_for_scope_for_derived_tenant_model(self):
        self._activate(tenant=self.tenant_a)
        installed_ct = ContentType.objects.get_for_model(InstalledSoftware)
        with self.assertRaises(DRFValidationError):
            validate_gfk_target_tenant(installed_ct, self.installed_b.pk)

    def test_serializer_rejects_content_type_outside_limit_choices_to(self):
        self._activate(tenant=self.tenant_a)
        subscription_ct = ContentType.objects.get_for_model(Subscription)
        serializer = SubscriptionAssignmentSerializer(
            data={"subscription_id": self.sub_a.pk, "content_type": subscription_ct.pk, "object_id": self.sub_a.pk}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("content_type", serializer.errors)

    def test_content_type_limit_helper_rejects_excluded_type(self):
        subscription_ct = ContentType.objects.get_for_model(Subscription)
        with self.assertRaises(DRFValidationError):
            validate_gfk_content_type_limit(subscription_ct, SubscriptionAssignment)

    def test_allowed_tenant_ids_for_scope_paths(self):
        self.assertEqual(
            allowed_tenant_ids_for_scope(Scope(Scope.TENANT, user=self.user, tenant=self.tenant_a)),
            [self.tenant_a.pk],
        )
        self.assertEqual(
            set(allowed_tenant_ids_for_scope(Scope(Scope.GROUP, user=self.user, group=self.group))),
            {self.tenant_a.pk, self.tenant_b.pk},
        )
        self.assertEqual(
            set(allowed_tenant_ids_for_scope(Scope(Scope.ALL_ACCESSIBLE, user=self.user))),
            {self.tenant_a.pk, self.tenant_b.pk, self.tenant_c.pk},
        )
        self.assertEqual(allowed_tenant_ids_for_scope(Scope(Scope.DENIED, user=self.user)), [])
        self.assertEqual(allowed_tenant_ids_for_scope(Scope(Scope.SYSTEM)), [])

    def test_instance_tenant_handles_direct_lookup_missing_and_undeclared(self):
        self.assertIsNone(instance_tenant(None))
        self.assertEqual(instance_tenant(self.asset_b), self.tenant_b)
        self.assertEqual(instance_tenant(self.installed_b), self.tenant_b)
        self.assertIsNone(instance_tenant(InstalledSoftware()))
        self.assertIsNone(instance_tenant(ContactRole()))

    def test_scope_denied_rejects_and_system_resolves_target(self):
        self._activate(user=self.user)
        with self.assertRaises(DRFValidationError):
            validate_gfk_target_tenant(self.asset_ct, self.asset_a.pk)
        set_current_tenant(None)
        set_current_tenant_group(None)
        set_current_all_accessible(False)
        set_current_user(None)
        self.assertEqual(validate_gfk_target_tenant(self.asset_ct, self.asset_a.pk), self.asset_a)

    def test_scoped_queryset_non_scoping_manager_fallbacks(self):
        scope = Scope(Scope.TENANT, user=self.user, tenant=self.tenant_a)

        def fake_model(real_model, *, tenant_lookup=None, has_tenant=True, **attrs):
            def get_field(name):
                if name == "tenant" and has_tenant:
                    return object()
                raise FieldDoesNotExist(name)

            return SimpleNamespace(
                _meta=SimpleNamespace(get_field=get_field),
                _default_manager=SimpleNamespace(all=lambda: QuerySet(model=real_model)),
                tenant_lookup=tenant_lookup,
                **attrs,
            )

        contact_model = fake_model(Contact, allow_global_tenant=True)
        contact_qs = _scoped_gfk_target_queryset(contact_model, scope)
        self.assertIn('"tenant_id" IS NULL', str(contact_qs.query))

        for real_model, deny_global in ((InstalledSoftware, True), (KitItem, False)):
            lookup_model = fake_model(
                real_model, tenant_lookup="asset__tenant", deny_global_tenant=deny_global, has_tenant=False
            )
            if real_model is KitItem:
                lookup_model.tenant_lookup = "kit__tenant"
            lookup_qs = _scoped_gfk_target_queryset(lookup_model, scope)
            self.assertIsInstance(lookup_qs, QuerySet)

        self_model = fake_model(Tenant, tenant_scope_self="tenant")
        self_qs = _scoped_gfk_target_queryset(self_model, scope)
        self.assertTrue(self_qs.query.is_empty())

    def test_none_strategy_global_model_and_undeclared_tenant_attr(self):
        tag = Tag.objects.create(name="SAS Tag", slug="sas-tag")
        tag_ct = ContentType.objects.get_for_model(Tag)
        self._activate(tenant=self.tenant_a)
        self.assertEqual(validate_gfk_target_tenant(tag_ct, tag.pk), tag)
        with self.assertRaises(DRFValidationError):
            validate_gfk_target_tenant(ContentType.objects.get_for_model(ContactAssignment), 1)

    def test_target_validation_rejects_non_integer_pk_and_bad_object_id(self):
        session_ct = ContentType.objects.get(app_label="sessions", model="session")
        with self.assertRaises(DRFValidationError):
            validate_gfk_target_tenant(session_ct, 1)
        self._activate(tenant=self.tenant_a)
        with self.assertRaises(DRFValidationError):
            validate_gfk_target_tenant(self.asset_ct, "not-a-number")

    def test_content_type_limit_helper_edge_paths(self):
        validate_gfk_content_type_limit(None, SubscriptionAssignment)
        validate_gfk_content_type_limit(self.asset_ct, SubscriptionAssignment, field_name="does_not_exist")
        allowed_ct = ContentType.objects.get(app_label="inventory", model="componentstock")
        validate_gfk_content_type_limit(allowed_ct, TenantResourceGrant, field_name="resource_type")
        with self.assertRaises(DRFValidationError):
            validate_gfk_content_type_limit(self.asset_ct, TenantResourceGrant, field_name="resource_type")
        for limit, should_raise in (({"model": "asset"}, False), ({"model": "location"}, True)):
            fake_model = mock.Mock()
            fake_model._meta.get_field.return_value.get_limit_choices_to.return_value = limit
            if should_raise:
                with self.assertRaises(DRFValidationError):
                    validate_gfk_content_type_limit(self.asset_ct, fake_model)
            else:
                validate_gfk_content_type_limit(self.asset_ct, fake_model)

    def test_validate_without_target_fields_is_noop(self):
        self._activate(tenant=self.tenant_a)
        self.assertEqual(SubscriptionAssignmentSerializer().validate({}), {})

    def test_update_path_resolves_instance_target_and_subscription(self):
        self._activate(tenant=self.tenant_a)
        assignment = SubscriptionAssignment.objects.create(
            subscription=self.sub_a, content_type=self.asset_ct, object_id=self.asset_a.pk
        )
        serializer = SubscriptionAssignmentSerializer(instance=assignment, data={"notes": "updated"}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
