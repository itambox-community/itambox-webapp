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
