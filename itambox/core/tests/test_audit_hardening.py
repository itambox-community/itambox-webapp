"""Regression tests for the audit, middleware, OIDC and token hardening fixes."""

from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from core.auth import oidc
from core.managers import set_current_tenant
from core.models import ChangeLoggingMixin, ObjectChange
from core.tests.mixins import grant
from extras.models import NotificationChannel
from itambox.middleware import CSPMiddleware, CurrentUserMiddleware, get_current_user
from organization.models import Role, Tenant
from users.models import Token

User = get_user_model()

CHANNEL_PERMS = [
    "extras.view_notificationchannel",
    "extras.add_notificationchannel",
    "extras.change_notificationchannel",
    "extras.delete_notificationchannel",
]


def _channel(name, tenant):
    return NotificationChannel.objects.create(name=name, channel_type=NotificationChannel.TYPE_IN_APP, tenant=tenant)


class RestDeleteChangelogTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Audit Tenant", slug="audit-tenant")
        role = Role.objects.create(tenant=self.tenant, name="channel role", permissions=CHANNEL_PERMS)
        self.user = User.objects.create_user(username="audit-member", password="pw")
        grant(self.user, self.tenant, role)
        set_current_tenant(self.tenant)
        self.channel = _channel("Audit channel", self.tenant)
        self.token = Token.objects.create(user=self.user, tenant=self.tenant)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")

    def tearDown(self):
        set_current_tenant(None)

    def test_delete_keeps_changelog_message_on_the_audited_row(self):
        url = reverse("api:extras_api:notificationchannel-detail", kwargs={"pk": self.channel.pk})
        etag = self.client.get(url)["ETag"]
        real = ChangeLoggingMixin._log_change
        with mock.patch.object(ChangeLoggingMixin, "_log_change", autospec=True, side_effect=real) as spy:
            log_change = SimpleNamespace(
                call_args_list=[mock.call(*c.args[1:], **c.kwargs) for c in spy.call_args_list]
            )
            response = self.client.delete(
                url, {"changelog_message": "retired by audit"}, format="json", HTTP_IF_MATCH=etag
            )
            log_change.call_args_list = [mock.call(*c.args[1:], **c.kwargs) for c in spy.call_args_list]
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, getattr(response, "data", None))
        delete_calls = [c for c in log_change.call_args_list if c.kwargs.get("action") == "delete"]
        self.assertEqual(len(delete_calls), 1)
        self.assertEqual(delete_calls[0].kwargs["message"], "retired by audit")
        self.assertIsNotNone(delete_calls[0].kwargs["prechange_data"])
        self.assertTrue(ObjectChange.objects.filter(changed_object_id=self.channel.pk, action="delete").exists())


class ChangeLoggingStateResetTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Reset Tenant", slug="reset-tenant")
        set_current_tenant(self.tenant)
        self.addCleanup(set_current_tenant, None)

    def test_transient_state_is_cleared_after_save(self):
        channel = _channel("Reset channel", self.tenant)
        channel._changelog_message = "first"
        channel.name = "Reset channel 2"
        channel.save()
        self.assertEqual(channel._changelog_message, "")
        self.assertIsNone(channel._changelog_action)
        self.assertIsNone(channel._prechange_snapshot)

    def test_delete_then_restore_on_one_instance_does_not_log_restore_as_delete(self):
        channel = _channel("Restore channel", self.tenant)
        channel.delete()
        self.assertIsNone(channel._changelog_action)
        self.assertFalse(channel._force_hard_delete)


class CurrentUserMiddlewareExceptionSafetyTests(TestCase):
    def test_context_is_released_for_base_exceptions(self):
        user = User.objects.create_user(username="ctx-user", password="pw")
        request = RequestFactory().get("/")
        request.user = user

        def get_response(_request):
            self.assertEqual(get_current_user(), user)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            CurrentUserMiddleware(get_response)(request)
        self.assertIsNone(get_current_user())


class SuperuserSwitchParamTests(TestCase):
    def test_non_numeric_switch_tenant_never_reaches_the_session(self):
        from importlib import import_module

        from django.conf import settings
        from django.contrib.messages.storage.fallback import FallbackStorage

        from itambox.middleware import TenantMiddleware

        user = User.objects.create_superuser(username="sw-super", email="sw@example.com", password="pw")
        request = RequestFactory().get("/?switch_tenant=abc")
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request._messages = FallbackStorage(request)
        CurrentUserMiddleware(get_response=lambda r: None).process_request(request)
        TenantMiddleware(get_response=lambda r: None).process_request(request)
        self.assertNotEqual(request.session.get("active_tenant_id"), "abc")
        # A later request with the same session must not crash.
        follow_up = RequestFactory().get("/")
        follow_up.user = user
        follow_up.session = request.session
        follow_up._messages = FallbackStorage(follow_up)
        TenantMiddleware(get_response=lambda r: None).process_request(follow_up)


class CSPHardeningTests(SimpleTestCase):
    @staticmethod
    def _request(session_key="sess-1", **headers):
        return SimpleNamespace(headers=headers, session=SimpleNamespace(session_key=session_key))

    def test_client_chosen_nonce_is_not_reflected(self):
        observed = []

        def get_response(request):
            observed.append(request.csp_nonce)
            return HttpResponse("fragment")

        request = self._request(**{"HX-Request": "true", "X-CSP-Nonce": "attackerNonce_1234"})
        response = CSPMiddleware(get_response)(request)
        self.assertNotEqual(observed[0], "attackerNonce_1234")
        self.assertNotIn("attackerNonce_1234", response["Content-Security-Policy"])

    def test_server_issued_nonce_is_reused_for_the_same_session_only(self):
        issued = CSPMiddleware._issue_nonce(self._request())
        observed = []

        def get_response(request):
            observed.append(request.csp_nonce)
            return HttpResponse("fragment")

        CSPMiddleware(get_response)(self._request(**{"HX-Request": "true", "X-CSP-Nonce": issued}))
        CSPMiddleware(get_response)(self._request("sess-2", **{"HX-Request": "true", "X-CSP-Nonce": issued}))
        self.assertEqual(observed[0], issued)
        self.assertNotEqual(observed[1], issued)

    def test_unused_font_host_is_not_allowlisted(self):
        response = CSPMiddleware(lambda r: HttpResponse("ok"))(self._request())
        self.assertNotIn("rsms.me", response["Content-Security-Policy"])


class TenantOidcConfigTests(SimpleTestCase):
    def test_tenant_config_does_not_borrow_global_oidc_settings(self):
        tenant = SimpleNamespace(slug="acme")
        incomplete = {"enabled": True}
        with override_settings(
            ITAMBOX_TENANT_OIDC_CONFIGS={"acme": incomplete},
            OIDC_RP_CLIENT_ID="global-id",
            OIDC_RP_CLIENT_SECRET="global-secret",
            OIDC_OP_AUTHORIZATION_ENDPOINT="https://idp.example/auth",
            OIDC_OP_TOKEN_ENDPOINT="https://idp.example/token",
            OIDC_OP_USER_ENDPOINT="https://idp.example/user",
            OIDC_OP_JWKS_ENDPOINT="https://idp.example/jwks",
        ):
            self.assertIsNone(oidc._usable_tenant_oidc_config(tenant))

    def test_helper_used_is_the_tenant_variant(self):
        tenant = SimpleNamespace(slug="acme")
        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"enabled": True}}):
            with mock.patch.object(oidc, "is_usable_tenant_oidc_config", return_value=True) as tenant_check:
                self.assertEqual(oidc._usable_tenant_oidc_config(tenant), {"enabled": True})
        tenant_check.assert_called_once()


class TokenTenantRequirementTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tok-user", password="pw")
        set_current_tenant(None)

    def test_token_without_tenant_context_fails_closed_and_creates_nothing(self):
        tenants_before = Tenant._base_manager.count()
        with self.assertRaises(ValidationError):
            Token.objects.create(user=self.user)
        self.assertEqual(Tenant._base_manager.count(), tenants_before)
        self.assertFalse(Token.objects.filter(user=self.user).exists())

    def test_token_uses_the_active_tenant(self):
        tenant = Tenant.objects.create(name="Tok Tenant", slug="tok-tenant")
        set_current_tenant(tenant)
        self.addCleanup(set_current_tenant, None)
        self.assertEqual(Token.objects.create(user=self.user).tenant_id, tenant.pk)

    def test_token_does_not_fall_back_to_a_soft_deleted_tenant(self):
        tenant = Tenant.objects.create(name="Gone Tenant", slug="gone-tenant")
        tenant.delete()
        with self.assertRaises(ValidationError):
            Token.objects.create(user=self.user)


class BulkEditAndTokenViewBranchTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Bulk Tenant", slug="bulk-tenant")
        self.other_tenant = Tenant.objects.create(name="Bulk Other", slug="bulk-other")
        role = Role.objects.create(tenant=self.tenant, name="bulk role", permissions=CHANNEL_PERMS)
        self.user = User.objects.create_user(username="bulk-member", password="pw")
        grant(self.user, self.tenant, role)
        set_current_tenant(self.tenant)
        self.addCleanup(set_current_tenant, None)

    @staticmethod
    def _request_with_messages(user, method="post", data=None):
        from importlib import import_module

        from django.conf import settings
        from django.contrib.messages.storage.fallback import FallbackStorage

        factory = RequestFactory()
        request = factory.post("/", data or {}) if method == "post" else factory.get("/")
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request._messages = FallbackStorage(request)
        return request

    def test_validate_target_tenant_perm_covers_empty_allowed_and_denied(self):
        from itambox.views.generic.bulk import ObjectBulkEditView

        req = self._request_with_messages(self.user)
        errors = []
        form_none = SimpleNamespace(cleaned_data={"tenant": None}, add_error=lambda f, m: errors.append((f, m)))
        self.assertTrue(
            ObjectBulkEditView._validate_target_tenant_perm(req, form_none, NotificationChannel, ["tenant"])
        )

        form_allowed = SimpleNamespace(
            cleaned_data={"tenant": self.tenant}, add_error=lambda f, m: errors.append((f, m))
        )
        self.assertTrue(
            ObjectBulkEditView._validate_target_tenant_perm(req, form_allowed, NotificationChannel, ["tenant"])
        )

        form_denied = SimpleNamespace(
            cleaned_data={"tenant": self.other_tenant}, add_error=lambda f, m: errors.append((f, m))
        )
        self.assertFalse(
            ObjectBulkEditView._validate_target_tenant_perm(req, form_denied, NotificationChannel, ["tenant"])
        )
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][0], "tenant")

    def test_report_bulk_edit_form_errors_warns_when_nothing_selected(self):
        from itambox.views.generic.bulk import ObjectBulkEditView

        req = self._request_with_messages(self.user)
        empty_form = SimpleNamespace(cleaned_data={}, errors={})
        ObjectBulkEditView._report_bulk_edit_form_errors(req, empty_form, [])
        stored = [str(m) for m in req._messages]
        self.assertTrue(any("selected" in msg.lower() for msg in stored))

    def test_apply_bulk_edit_clears_empty_relation_and_sets_tags_without_log_m2m(self):
        from itambox.views.generic.bulk import ObjectBulkEditView

        tag_calls = []
        fake_tags = SimpleNamespace(
            values_list=lambda *_a, **_kw: [1],
            set=lambda vals: tag_calls.append(vals),
        )
        fake_row = SimpleNamespace(
            parent_id="old",
            full_clean=lambda: None,
            save=lambda: None,
            tags=fake_tags,
        )
        fake_field = SimpleNamespace(is_relation=True, attname="parent_id")
        fake_model = SimpleNamespace(_meta=SimpleNamespace(get_field=lambda _name: fake_field))
        fake_form = SimpleNamespace(
            cleaned_data={"parent": "", "add_tags": [SimpleNamespace(pk=2)], "remove_tags": None}
        )
        count = ObjectBulkEditView._apply_bulk_edit(
            [fake_row], fake_model, fake_form, ["parent"], ["parent", "add_tags"]
        )
        self.assertEqual(count, 1)
        self.assertIsNone(fake_row.parent_id)
        self.assertEqual(tag_calls, [[1, 2]])

    def test_handle_bulk_edit_apply_denied_tenant_and_validation_error(self):
        from itambox.views.generic.bulk import ObjectBulkEditView

        channel = _channel("Bulk channel", self.tenant)
        req = self._request_with_messages(self.user, data={"_selected_fields": ["tenant"]})
        req.active_tenant = self.tenant
        view = ObjectBulkEditView()
        view.request = req
        view.render_to_response = lambda ctx: HttpResponse(f"rendered:{ctx['model_name']}")

        denied_form = SimpleNamespace(
            is_valid=lambda: True,
            cleaned_data={"tenant": self.other_tenant},
            add_error=lambda *_a: None,
        )
        with mock.patch.object(view, "_get_bulk_edit_form", return_value=denied_form):
            resp, _form = view._handle_bulk_edit_apply(
                req, NotificationChannel, [channel], [channel.pk], "/", ["tenant"], ["tenant"]
            )
        self.assertEqual(resp.status_code, 200)

        valid_form = SimpleNamespace(is_valid=lambda: True, cleaned_data={"name": "New"})
        with (
            mock.patch.object(view, "_get_bulk_edit_form", return_value=valid_form),
            mock.patch.object(view, "_apply_bulk_edit", side_effect=ValidationError("boom")),
        ):
            resp2, _form2 = view._handle_bulk_edit_apply(
                req, NotificationChannel, [channel], [channel.pk], "/", ["name"], ["name"]
            )
        self.assertEqual(resp2.status_code, 302)

    def test_user_api_tokens_view_handles_validation_error_without_tenant(self):
        from users.views import UserApiTokensView

        set_current_tenant(None)
        req = self._request_with_messages(self.user, data={"description": "no-tenant", "write_enabled": "on"})
        resp = UserApiTokensView().post(req)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse("users:user_api_tokens"))
        self.assertFalse(Token.objects.filter(user=self.user, description="no-tenant").exists())
