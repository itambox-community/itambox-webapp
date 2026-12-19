"""Branch coverage for the ``users.forms`` package modules (#1204).

The forms moved into ``users/forms/`` unchanged; these tests pin the branches
the move made count as changed lines: fallbacks, rejection paths and the
reconciliation of grants, scopes and memberships.
"""

from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import QueryDict
from django.test import TestCase

from assets.models import Asset
from organization.models import Membership, Role, RoleGrant, RoleGrantScope, TenantGroup
from users.forms import (
    GroupManagedRoleGrantForm,
    GroupManagedRoleGrantFormSet,
    TableConfigForm,
    TokenForm,
    UserBulkEditForm,
    UserForm,
    UserGroupForm,
    UserPreferencesForm,
)
from users.models import GroupMembership, UserGroup, UserPreference
from users.tests.test_user_groups import make_tenant, make_user, managed_form_data

User = get_user_model()


class UserPreferencesFormBranchTests(TestCase):
    def setUp(self):
        self.user = make_user("prefs-user")

    def test_invalid_stored_values_fall_back_to_defaults(self):
        UserPreference.objects.create(
            user=self.user,
            data={"pagination": {"per_page": 99999}, "theme": {"theme": "bogus"}, "default_workspace": "nope"},
        )
        form = UserPreferencesForm(self.user)
        self.assertEqual(form.fields["theme"].initial, UserPreference.DEFAULT_THEME)
        self.assertEqual(form.fields["default_workspace"].initial, "")

    def test_unreadable_preferences_degrade_to_defaults(self):
        with mock.patch.object(UserPreference.objects, "filter", side_effect=RuntimeError("boom")):
            form = UserPreferencesForm(self.user)
        self.assertEqual(form.fields["theme"].initial, UserPreference.DEFAULT_THEME)

    def test_language_falls_back_to_language_code(self):
        with mock.patch("users.forms.account.translation.get_language", return_value="xx"):
            form = UserPreferencesForm(self.user)
        self.assertEqual(form.fields["language"].initial, settings.LANGUAGE_CODE)

    def test_save_initialises_missing_data(self):
        prefs = mock.Mock(data=None)
        form = UserPreferencesForm(self.user)
        form.cleaned_data = {"pagination_per_page": "25", "theme": "bogus", "language": "", "default_workspace": ""}
        with mock.patch.object(UserPreference.objects, "get_or_create", return_value=(prefs, False)):
            form.save()
        self.assertEqual(prefs.data["theme"]["theme"], UserPreference.DEFAULT_THEME)
        prefs.save.assert_called_once()


class FakeColumn:
    def __init__(self, verbose_name):
        self.verbose_name = verbose_name


def fake_table(**meta_attrs):
    columns = {"name": FakeColumn("Name"), "pk": FakeColumn("pk"), "tag": FakeColumn("Tag")}
    meta = type("Meta", (), {"model": Asset, **meta_attrs})
    return type("FakeTable", (), {"Meta": meta, "columns": columns, "base_columns": columns})


class TableConfigFormBranchTests(TestCase):
    def test_falls_back_to_meta_fields(self):
        form = TableConfigForm(fake_table(fields=("name",)), user_config={})
        self.assertEqual([name for name, _ in form.fields["columns"].choices], ["name"])
        self.assertEqual(form.table_name, "assets.asset")

    def test_falls_back_to_all_non_excluded_columns(self):
        form = TableConfigForm(fake_table(), user_config={})
        self.assertEqual({name for name, _ in form.fields["columns"].choices}, {"name", "tag"})

    def test_table_name_without_table(self):
        form = TableConfigForm(fake_table(), user_config={})
        form.table = None
        self.assertIsNone(form.table_name)


class TokenFormBranchTests(TestCase):
    def test_allowed_ips_are_validated(self):
        bad = TokenForm(data={"description": "x", "allowed_ips": "10.0.0.0/24, not-an-ip"})
        self.assertFalse(bad.is_valid())
        self.assertIn("allowed_ips", bad.errors)

        good = TokenForm(data={"description": "x", "allowed_ips": "10.0.0.0/24\n192.168.1.5"})
        good.full_clean()
        self.assertEqual(good.cleaned_data["allowed_ips"], ["10.0.0.0/24", "192.168.1.5"])


class UserFormBranchTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser("bf-root", "bf-root@example.com", "pw")
        self.operator = User.objects.create_user("bf-operator", "bf-op@example.com", "pw")

    def data(self, **overrides):
        data = {"username": "bf-target", "is_active": "on", "can_login": "on", "password": "pw-12345-xyz"}
        data.update(overrides)
        return data

    def test_non_superuser_keeps_existing_privileged_flags(self):
        target = User.objects.create_user("bf-priv", "bf-priv@example.com", "pw", is_staff=True, is_superuser=True)
        form = UserForm(
            data=self.data(username="bf-priv", is_staff="on", is_superuser="on"), instance=target, user=self.operator
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data["is_staff"])
        self.assertTrue(form.cleaned_data["is_superuser"])
        self.assertNotIn("password", form.fields)

    def test_non_superuser_cannot_grant_privileged_flags(self):
        form = UserForm(data=self.data(is_staff="on", is_superuser="on"), user=self.operator)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data["is_staff"])
        self.assertFalse(form.cleaned_data["is_superuser"])

    def test_save_sets_the_password(self):
        form = UserForm(data=self.data(), user=self.superuser)
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertTrue(user.check_password("pw-12345-xyz"))

    def test_existing_account_password_help_text(self):
        target = User.objects.create_user("bf-existing", "bf-ex@example.com", "pw")
        form = UserForm(instance=target, user=self.superuser)
        self.assertFalse(form.fields["password"].required)


class UserBulkEditFormBranchTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser("bb-root", "bb-root@example.com", "pw")
        self.operator = User.objects.create_user("bb-operator", "bb-op@example.com", "pw")

    def test_defaults_model_and_strips_forbidden_fields(self):
        form = UserBulkEditForm(request_user=self.superuser)
        self.assertNotIn("password", form.fields)
        self.assertNotIn("username", form.fields)
        self.assertFalse(form.fields["is_staff"].disabled)

    def test_non_superuser_privileged_fields_are_disabled(self):
        form = UserBulkEditForm(request_user=self.operator)
        for name in ("is_superuser", "is_staff", "can_login"):
            self.assertTrue(form.fields[name].disabled)

    def test_selected_null_boolean_is_rejected(self):
        form = UserBulkEditForm(
            data=QueryDict("_selected_fields=is_active&_selected_fields=is_staff"), request_user=self.superuser
        )
        self.assertFalse(form.is_valid())
        self.assertIn("is_active", form.errors)
        self.assertIn("is_staff", form.errors)

    def test_non_superuser_selecting_privileged_field_is_rejected(self):
        form = UserBulkEditForm(data=QueryDict("_selected_fields=is_staff"), request_user=self.operator)
        self.assertFalse(form.is_valid())


class GroupFormBase(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser("gf-root", "gf-root@example.com", "pw")
        self.provider = make_tenant("GF Provider", provider=True)
        self.tenant_group = TenantGroup.objects.create(name="GF Managed", slug="gf-managed")
        self.customer = make_tenant("GF Customer", managed_by=self.provider, group=self.tenant_group)
        self.customer2 = make_tenant("GF Customer Two", managed_by=self.provider)
        self.role = Role.objects.create(tenant=self.provider, name="GF Tech", permissions=["assets.view_asset"])
        self.role2 = Role.objects.create(tenant=self.provider, name="GF Auditor", permissions=["assets.view_asset"])
        self.role3 = Role.objects.create(tenant=self.provider, name="GF Viewer", permissions=["assets.view_asset"])
        self.member = Membership.objects.create(user=make_user("gf-member"), tenant=self.provider)

    def formset(self, rows, owner=None, user=None, **kwargs):
        return GroupManagedRoleGrantFormSet(
            managed_form_data(rows, **kwargs),
            prefix="managed",
            form_kwargs={"owner": owner or self.provider, "requesting_user": user or self.superuser},
        )

    def group_data(self, rows=(), **overrides):
        data = {
            "name": "GF Team",
            "description": "",
            "tenant": self.provider.pk,
            "roles": [self.role.pk],
            "members": [self.member.pk],
            "is_active": True,
        }
        data.update(overrides)
        data.update(managed_form_data(list(rows)))
        return data


class GroupManagedRoleGrantFormBranchTests(GroupFormBase):
    def test_form_without_owner_keeps_default_pickers(self):
        form = GroupManagedRoleGrantForm(owner=None)
        self.assertEqual(form.fields["role"].queryset.count(), 0)

    def test_empty_and_deleted_rows_are_skipped(self):
        formset = self.formset([{"role": self.role, "scope": "explicit", "delete": "on"}])
        self.assertTrue(formset.is_valid(), formset.errors)

    def test_non_provider_owner_is_rejected(self):
        role = Role.objects.create(tenant=self.customer, name="GF Local", permissions=["assets.view_asset"])
        formset = self.formset(
            [{"role": role, "scope": "explicit", "tenants": [self.customer]}],
            owner=self.customer,
        )
        self.assertFalse(formset.is_valid())

    def test_tenant_group_scope_requires_a_group(self):
        formset = self.formset([{"role": self.role, "scope": RoleGrantScope.SCOPE_TENANT_GROUP}])
        self.assertFalse(formset.is_valid())
        self.assertIn("scope_group", formset.forms[0].errors)

    def test_explicit_scope_requires_a_tenant(self):
        formset = self.formset([{"role": self.role, "scope": "explicit"}])
        self.assertFalse(formset.is_valid())
        self.assertIn("assigned_tenants", formset.forms[0].errors)

    def test_requesting_user_without_authority_is_rejected(self):
        nobody = make_user("gf-nobody")
        formset = self.formset(
            [{"role": self.role, "scope": "explicit", "tenants": [self.customer]}],
            user=nobody,
        )
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.forms[0].non_field_errors())

    def test_duplicate_tenant_group_rows_are_rejected(self):
        rows = [
            {"role": self.role, "scope": RoleGrantScope.SCOPE_TENANT_GROUP, "scope_group": self.tenant_group},
            {"role": self.role, "scope": RoleGrantScope.SCOPE_TENANT_GROUP, "scope_group": self.tenant_group},
        ]
        formset = self.formset(rows)
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.non_form_errors())

    def test_overlapping_explicit_tenants_are_rejected(self):
        rows = [
            {"role": self.role, "scope": "explicit", "tenants": [self.customer]},
            {"role": self.role, "scope": "explicit", "tenants": [self.customer, self.customer2]},
        ]
        formset = self.formset(rows)
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.non_form_errors())

    def test_all_managed_conflicts_with_other_rows_of_the_role(self):
        rows = [
            {"role": self.role, "scope": RoleGrantScope.SCOPE_ALL_MANAGED},
            {"role": self.role, "scope": "explicit", "tenants": [self.customer]},
        ]
        formset = self.formset(rows)
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.non_form_errors())


class UserGroupFormBranchTests(GroupFormBase):
    def test_membership_label_marks_inactive_members(self):
        membership = Membership.objects.create(user=make_user("gf-gone"), tenant=self.provider, is_active=False)
        label = str(UserGroupForm._membership_label(membership))
        self.assertIn("gf-gone@example.com", label)
        self.assertIn("[inactive]", label)

    def test_unusable_owner_value_is_rejected(self):
        form = UserGroupForm(data=self.group_data(tenant="not-a-number"), user=self.superuser)
        self.assertFalse(form.is_valid())
        self.assertIn("tenant", form.errors)

    def test_missing_owner_is_rejected(self):
        form = UserGroupForm(data=self.group_data(tenant=""), user=self.superuser)
        self.assertFalse(form.is_valid())
        self.assertIn("tenant", form.errors)

    def test_owner_cannot_be_changed_on_edit(self):
        group = UserGroup.objects.create(name="GF Fixed", tenant=self.provider)
        form = UserGroupForm(data=self.group_data(tenant=self.customer.pk), instance=group, user=self.superuser)
        self.assertFalse(form.is_valid())
        self.assertIn("tenant", form.errors)

    def test_deferred_save_syncs_after_save_m2m(self):
        form = UserGroupForm(data=self.group_data(), user=self.superuser)
        self.assertTrue(form.is_valid(), form.errors)
        group = form.save(commit=False)
        group.save()
        self.assertFalse(group.role_grants.exists())
        form.save_m2m()
        self.assertTrue(group.role_grants.filter(role=self.role).exists())
        self.assertTrue(group.group_memberships.filter(membership=self.member).exists())

    def _create_with_all_scope_kinds(self):
        rows = [
            {"role": self.role2, "scope": RoleGrantScope.SCOPE_ALL_MANAGED},
            {"role": self.role3, "scope": RoleGrantScope.SCOPE_TENANT_GROUP, "scope_group": self.tenant_group},
            {"role": self.role, "scope": "explicit", "tenants": [self.customer]},
        ]
        form = UserGroupForm(data=self.group_data(rows), user=self.superuser)
        self.assertTrue(form.is_valid(), (form.errors, form.managed_formset.errors))
        return form.save()

    def test_unbound_edit_prefills_every_managed_scope_kind(self):
        group = self._create_with_all_scope_kinds()
        form = UserGroupForm(instance=group, user=self.superuser)
        scopes = {row["managed_scope"] for row in form.managed_formset.initial}
        self.assertEqual(
            scopes,
            {
                GroupManagedRoleGrantForm.SCOPE_EXPLICIT,
                RoleGrantScope.SCOPE_TENANT_GROUP,
                RoleGrantScope.SCOPE_ALL_MANAGED,
            },
        )

    def test_edit_reconciles_grants_scopes_and_memberships(self):
        group = self._create_with_all_scope_kinds()
        manual_before = GroupMembership.objects.get(user_group=group, membership=self.member)

        rows = [
            {"role": self.role, "scope": "explicit", "tenants": [self.customer2]},
            {"role": self.role2, "scope": RoleGrantScope.SCOPE_ALL_MANAGED, "delete": "on"},
        ]
        form = UserGroupForm(data=self.group_data(rows), instance=group, user=self.superuser)
        self.assertTrue(form.is_valid(), (form.errors, form.managed_formset.errors))
        form.save()

        # role2/role3 grants are gone; role keeps its own scope and swaps the explicit tenant
        self.assertEqual(set(group.role_grants.values_list("role_id", flat=True)), {self.role.pk})
        grant = RoleGrant.objects.get(user_group=group, role=self.role)
        self.assertEqual(
            set(grant.scopes.values_list("scope_type", "tenant_id")),
            {(RoleGrantScope.SCOPE_OWN, None), (RoleGrantScope.SCOPE_TENANT, self.customer2.pk)},
        )
        # the existing manual membership row is untouched, not recreated
        self.assertEqual(
            GroupMembership.objects.get(user_group=group, membership=self.member).pk,
            manual_before.pk,
        )
