"""Account-security boundary for user administration (#1320).

``email`` and ``is_active`` are global account attributes — the email is the
password-reset identity and ``is_active`` blocks sign-in in every tenant — so
changing them on an existing account requires the elevated
``users.change_user_account`` permission, not just ``users.change_user``.
These tests pin that boundary at the form, the edit view and the bulk edit,
including the shared-tenant anchoring of the elevated check: authority gained
in one tenant never authorizes an edit anchored in another. They also pin the
platform superuser/staff protection (non-superuser operators never administer
those accounts) and the per-row shared-tenant anchoring of the bulk edit under
a tenant-group scope.

Permissions are granted through roles only; a superuser actor appears solely
in the explicit cases that pin platform superusers as remaining allowed.
"""

from django.contrib.auth import get_user_model
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from core.tests.mixins import grant
from organization.forms.role_form import get_custom_permissions
from organization.models import Role, Tenant, TenantGroup
from users.forms import UserBulkEditForm, UserForm

User = get_user_model()

PLAIN_OPERATOR_PERMISSIONS = ["users.view_user", "users.change_user"]
ELEVATED_OPERATOR_PERMISSIONS = PLAIN_OPERATOR_PERMISSIONS + ["users.change_user_account"]


class AccountSecurityFixtures(TestCase):
    """Two tenants, three operators with different permission shapes, one target."""

    def setUp(self):
        self.tenant_a = Tenant.objects.create(name="Sec A", slug="sec-a")
        self.tenant_b = Tenant.objects.create(name="Sec B", slug="sec-b")

        self.plain_role_a = Role.objects.create(
            tenant=self.tenant_a, name="Plain user admin A", permissions=list(PLAIN_OPERATOR_PERMISSIONS)
        )
        self.elevated_role_a = Role.objects.create(
            tenant=self.tenant_a, name="Elevated user admin A", permissions=list(ELEVATED_OPERATOR_PERMISSIONS)
        )
        self.elevated_role_b = Role.objects.create(
            tenant=self.tenant_b, name="Elevated user admin B", permissions=list(ELEVATED_OPERATOR_PERMISSIONS)
        )
        self.member_role = Role.objects.create(tenant=self.tenant_a, name="Sec member", permissions=["users.view_user"])

        # change_user only, in tenant A.
        self.plain_operator = User.objects.create_user(username="plain_op", password="plain-op-pass-1")
        grant(self.plain_operator, self.tenant_a, self.plain_role_a)

        # change_user + the elevated account-security permission, in tenant A.
        self.elevated_operator = User.objects.create_user(username="elevated_op", password="elevated-op-pass-1")
        grant(self.elevated_operator, self.tenant_a, self.elevated_role_a)

        # change_user in A, but the elevated permission only in B (where the
        # target is not a member): must not authorize edits anchored in A.
        self.wrong_tenant_operator = User.objects.create_user(
            username="wrong_tenant_op", password="wrong-tenant-op-pass-1"
        )
        grant(self.wrong_tenant_operator, self.tenant_a, self.plain_role_a)
        grant(self.wrong_tenant_operator, self.tenant_b, self.elevated_role_b)

        # Same-tenant target: member of A only.
        self.target = User.objects.create_user(
            username="sec_target",
            password="sec-target-pass-1",
            email="target@example.com",
            first_name="Ada",
        )
        grant(self.target, self.tenant_a, self.member_role)

        # Privileged targets sharing tenant A: a platform superuser and a staff
        # account. Non-superuser operators must never administer their
        # account-security attributes, even with the elevated permission.
        self.superuser_target = User.objects.create_superuser(
            username="sec_superuser_target",
            password="sec-superuser-target-pass-1",
            email="superuser-target@example.com",
        )
        grant(self.superuser_target, self.tenant_a, self.member_role)

        self.staff_target = User.objects.create_user(
            username="sec_staff_target",
            password="sec-staff-target-pass-1",
            email="staff-target@example.com",
            is_staff=True,
        )
        grant(self.staff_target, self.tenant_a, self.member_role)

        # Platform superuser actor: remains allowed on every target.
        self.superuser_actor = User.objects.create_superuser(
            username="sec_superuser_actor",
            password="sec-superuser-actor-pass-1",
            email="superuser-actor@example.com",
        )

    # ------------------------------------------------------------------ helpers
    def _login(self, user, *, tenant):
        self.client.force_login(user)
        session = self.client.session
        session.pop("active_tenant_id", None)
        session.pop("active_all_accessible", None)
        session["active_tenant_id"] = tenant.pk
        session.save()

    def _url(self, name, **kwargs):
        return reverse(f"users:{name}", kwargs=kwargs)

    def _edit_payload(self, **overrides):
        payload = {
            "username": self.target.username,
            "first_name": self.target.first_name,
            "last_name": "",
            "email": self.target.email,
            "is_active": "on",
            "can_login": "on",
        }
        payload.update(overrides)
        return payload


class UserFormAccountSecurityTests(AccountSecurityFixtures):
    """Form-level gate: disabled fields take their initial value on POST."""

    def test_email_and_is_active_are_disabled_without_the_elevated_permission(self):
        form = UserForm(instance=self.target, user=self.plain_operator, can_administer_account=False)
        self.assertTrue(form.fields["email"].disabled)
        self.assertTrue(form.fields["is_active"].disabled)

    def test_gate_fails_closed_when_the_view_flag_is_absent(self):
        form = UserForm(instance=self.target, user=self.plain_operator)
        self.assertTrue(form.fields["email"].disabled)
        self.assertTrue(form.fields["is_active"].disabled)

    def test_email_and_is_active_stay_editable_with_the_elevated_permission(self):
        form = UserForm(instance=self.target, user=self.elevated_operator, can_administer_account=True)
        self.assertFalse(form.fields["email"].disabled)
        self.assertFalse(form.fields["is_active"].disabled)

    def test_provisioning_a_new_account_keeps_both_fields_editable(self):
        form = UserForm(user=self.plain_operator, can_administer_account=False)
        self.assertFalse(form.fields["email"].disabled)
        self.assertFalse(form.fields["is_active"].disabled)

    def test_crafted_post_cannot_change_email_or_is_active(self):
        form = UserForm(
            data=self._edit_payload(email="attacker@evil.example"),
            instance=self.target,
            user=self.plain_operator,
            can_administer_account=False,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, "target@example.com")
        self.assertTrue(self.target.is_active)

    def test_role_form_offers_the_permission_as_a_grantable_checkbox(self):
        codenames = [full for _key, _label, full in get_custom_permissions()]
        self.assertIn("users.change_user_account", codenames)


class UserEditViewAccountSecurityTests(AccountSecurityFixtures):
    """View-level regression tests: a plain change_user holder cannot do it."""

    def test_edit_get_renders_email_and_is_active_disabled_for_a_plain_operator(self):
        self._login(self.plain_operator, tenant=self.tenant_a)
        response = self.client.get(self._url("user_update", pk=self.target.pk))
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertTrue(form.fields["email"].disabled)
        self.assertTrue(form.fields["is_active"].disabled)

    def test_plain_change_user_holder_cannot_change_the_email(self):
        self._login(self.plain_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.target.pk),
            self._edit_payload(email="attacker@evil.example", first_name="Grace"),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        # The edit itself was allowed — only the account-security fields are gated.
        self.assertEqual(self.target.first_name, "Grace")
        self.assertEqual(self.target.email, "target@example.com")

    def test_plain_change_user_holder_cannot_deactivate_the_account(self):
        self._login(self.plain_operator, tenant=self.tenant_a)
        payload = self._edit_payload()
        del payload["is_active"]
        response = self.client.post(self._url("user_update", pk=self.target.pk), payload)
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)

    def test_elevated_holder_can_change_the_email(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.target.pk),
            self._edit_payload(email="new-address@example.com"),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, "new-address@example.com")
        self.assertTrue(self.target.is_active)

    def test_elevated_holder_can_deactivate_the_account(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        payload = self._edit_payload()
        del payload["is_active"]
        response = self.client.post(self._url("user_update", pk=self.target.pk), payload)
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)

    def test_elevated_permission_in_a_non_shared_tenant_does_not_authorize(self):
        """The elevated check is anchored at the shared tenants, like change_user."""
        self._login(self.wrong_tenant_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.target.pk),
            self._edit_payload(email="attacker@evil.example"),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, "target@example.com")
        self.assertTrue(self.target.is_active)


class UserBulkEditAccountSecurityTests(AccountSecurityFixtures):
    """Bulk edit: is_active is account-security, email is not bulk-editable at all."""

    def test_form_disables_is_active_without_the_elevated_permission(self):
        form = UserBulkEditForm(request_user=self.plain_operator, can_administer_account=False)
        self.assertTrue(form.fields["is_active"].disabled)

    def test_form_rejects_an_is_active_selection_without_the_elevated_permission(self):
        form = UserBulkEditForm(
            data=QueryDict("_selected_fields=is_active&is_active=False"),
            request_user=self.plain_operator,
            can_administer_account=False,
        )
        self.assertFalse(form.is_valid())

    def test_form_accepts_an_is_active_selection_with_the_elevated_permission(self):
        form = UserBulkEditForm(
            data=QueryDict("_selected_fields=is_active&is_active=False"),
            request_user=self.elevated_operator,
            can_administer_account=True,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_bulk_edit_view_leaves_is_active_untouched_for_a_plain_operator(self):
        self._login(self.plain_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_bulk_edit"),
            {
                "pk": [self.target.pk],
                "_selected_fields": ["is_active"],
                "is_active": "False",
                "_apply": "true",
            },
        )
        # The refusal happens at the per-row anchoring: the row is skipped and
        # the view redirects with a warning instead of re-rendering form errors.
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)

    def test_bulk_edit_view_applies_is_active_for_an_elevated_holder(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_bulk_edit"),
            {
                "pk": [self.target.pk],
                "_selected_fields": ["is_active"],
                "is_active": "False",
                "_apply": "true",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)


class PrivilegedTargetAccountSecurityTests(AccountSecurityFixtures):
    """Superuser/staff targets are untouchable for non-superuser operators.

    The elevated ``users.change_user_account`` permission never authorizes
    administering a platform superuser or staff account: their email is a
    platform credential (the password-reset identity) and deactivating them
    would lock out operational access. Only a superuser actor may.
    """

    def _payload_for(self, user, **overrides):
        payload = {
            "username": user.username,
            "first_name": user.first_name,
            "last_name": "",
            "email": user.email,
            "is_active": "on",
            "can_login": "on",
        }
        if user.is_staff:
            payload["is_staff"] = "on"
        if user.is_superuser:
            payload["is_superuser"] = "on"
        payload.update(overrides)
        return payload

    def test_elevated_operator_cannot_change_a_superuser_targets_email(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.superuser_target.pk),
            self._payload_for(self.superuser_target, email="attacker@evil.example"),
        )
        self.assertEqual(response.status_code, 302)
        self.superuser_target.refresh_from_db()
        self.assertEqual(self.superuser_target.email, "superuser-target@example.com")

    def test_elevated_operator_cannot_deactivate_a_superuser_target(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        payload = self._payload_for(self.superuser_target)
        del payload["is_active"]
        response = self.client.post(self._url("user_update", pk=self.superuser_target.pk), payload)
        self.assertEqual(response.status_code, 302)
        self.superuser_target.refresh_from_db()
        self.assertTrue(self.superuser_target.is_active)

    def test_elevated_operator_cannot_change_a_staff_targets_email(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.staff_target.pk),
            self._payload_for(self.staff_target, email="attacker@evil.example"),
        )
        self.assertEqual(response.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertEqual(self.staff_target.email, "staff-target@example.com")

    def test_elevated_operator_cannot_deactivate_a_staff_target(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        payload = self._payload_for(self.staff_target)
        del payload["is_active"]
        response = self.client.post(self._url("user_update", pk=self.staff_target.pk), payload)
        self.assertEqual(response.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertTrue(self.staff_target.is_active)

    def test_form_locks_account_fields_on_a_privileged_target_even_with_authority(self):
        """Defense in depth: the form locks the fields regardless of the view flag."""
        for target in (self.superuser_target, self.staff_target):
            with self.subTest(target=target.username):
                form = UserForm(instance=target, user=self.elevated_operator, can_administer_account=True)
                self.assertTrue(form.fields["email"].disabled)
                self.assertTrue(form.fields["is_active"].disabled)

    def test_form_keeps_account_fields_editable_for_a_superuser_actor(self):
        form = UserForm(instance=self.staff_target, user=self.superuser_actor, can_administer_account=True)
        self.assertFalse(form.fields["email"].disabled)
        self.assertFalse(form.fields["is_active"].disabled)

    def test_superuser_actor_can_change_a_staff_targets_email(self):
        self._login(self.superuser_actor, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_update", pk=self.staff_target.pk),
            self._payload_for(self.staff_target, email="new-staff-address@example.com"),
        )
        self.assertEqual(response.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertEqual(self.staff_target.email, "new-staff-address@example.com")

    def test_bulk_edit_skips_superuser_and_staff_rows_for_an_elevated_operator(self):
        self._login(self.elevated_operator, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_bulk_edit"),
            {
                "pk": [self.superuser_target.pk, self.staff_target.pk, self.target.pk],
                "_selected_fields": ["is_active"],
                "is_active": "False",
                "_apply": "true",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.superuser_target.refresh_from_db()
        self.staff_target.refresh_from_db()
        self.target.refresh_from_db()
        self.assertTrue(self.superuser_target.is_active)
        self.assertTrue(self.staff_target.is_active)
        self.assertFalse(self.target.is_active)

    def test_bulk_edit_superuser_actor_can_deactivate_a_privileged_target(self):
        self._login(self.superuser_actor, tenant=self.tenant_a)
        response = self.client.post(
            self._url("user_bulk_edit"),
            {
                "pk": [self.staff_target.pk],
                "_selected_fields": ["is_active"],
                "is_active": "False",
                "_apply": "true",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertFalse(self.staff_target.is_active)


class BulkEditTenantGroupScopeTests(AccountSecurityFixtures):
    """Per-row shared-tenant anchoring under an active tenant-group scope.

    The ambient permission gate aggregates over every accessible tenant of the
    group subtree, so a permission held in one tenant of the group must never
    authorize mutating a user row anchored in a sibling tenant.
    """

    def setUp(self):
        super().setUp()
        self.tenant_group = TenantGroup.objects.create(name="Sec Group", slug="sec-group")
        for tenant in (self.tenant_a, self.tenant_b):
            tenant.group = self.tenant_group
            tenant.save()

        # A target anchored in tenant B only: the wrong-tenant operator holds
        # the elevated permission there, so this row remains mutable.
        self.member_role_b = Role.objects.create(
            tenant=self.tenant_b, name="Sec member B", permissions=["users.view_user"]
        )
        self.target_b = User.objects.create_user(
            username="sec_target_b",
            password="sec-target-b-pass-1",
            email="target-b@example.com",
        )
        grant(self.target_b, self.tenant_b, self.member_role_b)

    def _login_group_scope(self, user):
        self.client.force_login(user)
        session = self.client.session
        session.pop("active_tenant_id", None)
        session.pop("active_all_accessible", None)
        session["active_tenant_group_id"] = self.tenant_group.pk
        session.save()

    def _bulk_deactivate(self, *targets):
        return self.client.post(
            self._url("user_bulk_edit"),
            {
                "pk": [target.pk for target in targets],
                "_selected_fields": ["is_active"],
                "is_active": "False",
                "_apply": "true",
            },
        )

    def test_group_scope_does_not_let_a_sibling_tenant_permission_deactivate_a_user(self):
        """wrong_tenant_operator is plain in A and elevated only in B."""
        self._login_group_scope(self.wrong_tenant_operator)
        response = self._bulk_deactivate(self.target)
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)

    def test_group_scope_still_allows_a_row_anchored_in_a_permitted_tenant(self):
        self._login_group_scope(self.wrong_tenant_operator)
        response = self._bulk_deactivate(self.target_b)
        self.assertEqual(response.status_code, 302)
        self.target_b.refresh_from_db()
        self.assertFalse(self.target_b.is_active)
