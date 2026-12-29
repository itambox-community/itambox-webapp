"""Account-security boundary for user administration (#1320).

``email`` and ``is_active`` are global account attributes — the email is the
password-reset identity and ``is_active`` blocks sign-in in every tenant — so
changing them on an existing account requires the elevated
``users.change_user_account`` permission, not just ``users.change_user``.
These tests pin that boundary at the form, the edit view and the bulk edit,
including the shared-tenant anchoring of the elevated check: authority gained
in one tenant never authorizes an edit anchored in another.

Permissions are granted through roles only — never through a superuser.
"""

from django.contrib.auth import get_user_model
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from core.tests.mixins import grant
from organization.forms.role_form import get_custom_permissions
from organization.models import Role, Tenant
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
        self.member_role = Role.objects.create(
            tenant=self.tenant_a, name="Sec member", permissions=["users.view_user"]
        )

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
        self.assertEqual(response.status_code, 200)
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
