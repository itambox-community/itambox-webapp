"""Teams Adaptive Card / Slack Block Kit webhook delivery coverage (#1259 PR 3)."""

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from assets.models import Asset, AssetType, Category, Manufacturer, StatusLabel
from core.events import send_notification_to_channel
from core.managers import set_current_membership, set_current_tenant
from extras.api.serializers import WebhookDeliverySerializer, WebhookEndpointSerializer
from extras.forms import WebhookEndpointForm
from extras.models import Event, EventRule, WebhookDelivery, WebhookEndpoint
from extras.services.event_snapshots import endpoint_requires_snapshot
from extras.tasks.webhooks import redeliver_webhook_delivery, send_webhook_task, send_webhook_test
from itambox.middleware import set_current_user
from organization.models import Tenant

User = get_user_model()

V1_ENVELOPE_MEMBERS = {
    "schema_version",
    "event_id",
    "delivery_id",
    "attempt",
    "tenant",
    "event",
    "model",
    "object_id",
    "timestamp",
    "data",
}


def _response(status_code=200):
    response = MagicMock(status_code=status_code)
    response.raise_for_status.return_value = None
    return response


class ChatFormatFixtureMixin:
    def make_fixtures(self):
        self.tenant = Tenant.objects.create(name="Chat Tenant", slug="chat-tenant")
        self.other_tenant = Tenant.objects.create(name="Other Chat Tenant", slug="other-chat-tenant")
        self.actor = User.objects.create_superuser(
            username="chat-admin", email="chat-admin@example.com", password="password"
        )
        self.mfr = Manufacturer.objects.create(name="Lenovo", slug="lenovo")
        self.category = Category.objects.create(name="Workstations", slug="workstations")
        self.asset_type = AssetType.objects.create(
            manufacturer=self.mfr,
            model="ThinkPad X1",
            slug="thinkpad-x1",
            category=self.category,
        )
        self.status_in_stock = StatusLabel.objects.create(name="In Stock", slug="in-stock", type="deployable")
        self.status_in_repair = StatusLabel.objects.create(name="In Repair", slug="in-repair", type="in_repair")
        self.asset = Asset.objects.create(
            name="ThinkPad X1 Carbon",
            asset_tag="AST-00042",
            serial_number="PF3ABC12",
            asset_type=self.asset_type,
            status=self.status_in_stock,
            tenant=self.tenant,
            purchase_date=date(2025, 1, 15),
        )
        self.asset_ct = ContentType.objects.get_for_model(Asset)

    def make_endpoint(
        self, *, url="https://example.com/hook", payload_format="auto", profile="metadata", tenant="default"
    ):
        if tenant == "default":
            tenant = self.tenant
        return WebhookEndpoint.objects.create(
            name=f"Chat endpoint {payload_format}",
            url=url,
            tenant=tenant,
            payload_profile=profile,
            payload_format=payload_format,
            secret="endpoint-signing-secret",
            retry_count=0,
            retry_backoff=0,
        )

    def make_rule(self, endpoint, *, tenant="default"):
        if tenant == "default":
            tenant = self.tenant
        return EventRule.objects.create(
            name=f"Rule {endpoint.name}",
            model=self.asset_ct,
            events=[Event.ACTION_UPDATE],
            action_type=EventRule.ACTION_WEBHOOK,
            webhook=endpoint,
            tenant=tenant,
            enabled=True,
        )

    def update_asset_status(self):
        self.asset.status = self.status_in_repair
        self.asset.save()

    def _latest_update_event(self):
        return Event._base_manager.filter(
            model=self.asset_ct, object_id=self.asset.pk, action=Event.ACTION_UPDATE
        ).latest("pk")


class EndpointRequiresSnapshotTests(ChatFormatFixtureMixin, SimpleTestCase):
    """Emission-time capture decision must match send-time format resolution."""

    def test_explicit_chat_formats_require_snapshot(self):
        for payload_format in ("slack", "teams"):
            with self.subTest(payload_format=payload_format):
                endpoint = SimpleNamespace(
                    payload_profile="metadata", payload_format=payload_format, url="https://x.example/h"
                )
                self.assertTrue(endpoint_requires_snapshot(endpoint))

    def test_auto_chat_hosts_require_snapshot(self):
        endpoint = SimpleNamespace(
            payload_profile="metadata", payload_format="auto", url="https://hooks.slack.com/services/T/B/X"
        )
        self.assertTrue(endpoint_requires_snapshot(endpoint))
        endpoint = SimpleNamespace(
            payload_profile="metadata",
            payload_format="auto",
            url="https://prod-00.westeurope.logic.azure.com/workflows/abc/triggers/manual",
        )
        self.assertTrue(endpoint_requires_snapshot(endpoint))

    def test_auto_plain_hosts_and_standard_do_not_require_snapshot(self):
        endpoint = SimpleNamespace(payload_profile="metadata", payload_format="auto", url="https://example.com/hook")
        self.assertFalse(endpoint_requires_snapshot(endpoint))
        endpoint = SimpleNamespace(
            payload_profile="metadata", payload_format="standard", url="https://hooks.slack.com/services/x"
        )
        self.assertFalse(endpoint_requires_snapshot(endpoint))

    def test_non_metadata_profile_always_requires_snapshot(self):
        endpoint = SimpleNamespace(payload_profile="summary", payload_format="standard", url="https://example.com/hook")
        self.assertTrue(endpoint_requires_snapshot(endpoint))

    def test_none_endpoint_requires_nothing(self):
        self.assertFalse(endpoint_requires_snapshot(None))


class ChatFormatDeliveryTests(ChatFormatFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.make_fixtures()

    def tearDown(self):
        set_current_tenant(None)
        set_current_membership(None)
        set_current_user(None)
        super().tearDown()

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    @patch("core.http.request_pinned")
    def test_explicit_slack_format_delivers_block_kit_with_deep_link(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(payload_format="slack")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        # Chat endpoints capture a curated snapshot even at metadata profile.
        self.assertTrue(event.snapshot)
        delivery = WebhookDelivery._base_manager.get(event=event)
        self.assertEqual(delivery.target_payload_format, "slack")

        payload = request_pinned.call_args.kwargs["json"]
        self.assertIn("text", payload)
        self.assertIn("blocks", payload)
        self.assertNotIn("schema_version", payload)
        block_types = [block["type"] for block in payload["blocks"]]
        self.assertIn("header", block_types)
        self.assertIn("actions", block_types)
        self.assertIn("context", block_types)
        header = next(block for block in payload["blocks"] if block["type"] == "header")
        self.assertIn("update", header["text"]["text"])
        fields_section = next(block for block in payload["blocks"] if "fields" in block)
        rendered_fields = "\n".join(field["text"] for field in fields_section["fields"])
        self.assertIn("AST-00042", rendered_fields)
        self.assertIn("*Action:*\nupdate", rendered_fields)
        actions = next(block for block in payload["blocks"] if block["type"] == "actions")
        self.assertTrue(actions["elements"][0]["url"].startswith("https://itam.example.com/"))
        footer = payload["blocks"][-1]["elements"][0]["text"]
        self.assertIn(str(event.pk), footer)
        # No endpoint secret material anywhere in the card.
        rendered = json.dumps(payload, default=str)
        self.assertNotIn("endpoint-signing-secret", rendered)

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    @patch("core.http.request_pinned")
    def test_explicit_teams_format_delivers_adaptive_card(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(payload_format="teams")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        delivery = WebhookDelivery._base_manager.get(event=event)
        self.assertEqual(delivery.target_payload_format, "teams")

        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"type", "attachments"})
        card = payload["attachments"][0]["content"]
        self.assertEqual(card["version"], "1.4")
        body_types = [block["type"] for block in card["body"]]
        self.assertIn("FactSet", body_types)
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        facts = {fact["title"]: fact["value"] for fact in fact_set["facts"]}
        self.assertEqual(facts["Action"], "update")
        self.assertIn("AST-00042", json.dumps(fact_set))
        self.assertEqual(card["actions"][0]["type"], "Action.OpenUrl")
        self.assertTrue(card["actions"][0]["url"].startswith("https://itam.example.com/"))
        self.assertIn(str(event.pk), card["body"][-1]["text"])

    @patch("core.http.request_pinned")
    def test_auto_format_detects_slack_host(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(url="https://hooks.slack.com/services/T000/B000/X", payload_format="auto")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        self.assertTrue(event.snapshot)
        payload = request_pinned.call_args.kwargs["json"]
        self.assertIn("blocks", payload)
        self.assertNotIn("schema_version", payload)

    @patch("core.http.request_pinned")
    def test_auto_format_detects_teams_workflows_host(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(
            url="https://prod-00.westeurope.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke",
            payload_format="auto",
        )
        self.make_rule(endpoint)

        self.update_asset_status()

        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"type", "attachments"})

    @patch("core.http.request_pinned")
    def test_auto_format_on_plain_host_keeps_standard_envelope_with_signature(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(url="https://example.com/hook", payload_format="auto")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        self.assertEqual(event.snapshot, {})
        call = request_pinned.call_args
        body = json.loads(call.kwargs["data"])
        self.assertEqual(set(body), V1_ENVELOPE_MEMBERS)
        self.assertEqual(body["event"], "update")
        self.assertTrue(call.kwargs["headers"]["X-Hub-Signature-256"].startswith("sha256="))

    @patch("core.http.request_pinned")
    def test_explicit_standard_wins_over_chat_host_detection(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(url="https://hooks.slack.com/services/T000/B000/X", payload_format="standard")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        self.assertEqual(event.snapshot, {})
        body = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(set(body), V1_ENVELOPE_MEMBERS)

    @patch("core.http.request_pinned")
    def test_explicit_slack_format_supports_custom_hosts(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(url="https://example.com/relay", payload_format="slack")
        self.make_rule(endpoint)

        self.update_asset_status()

        payload = request_pinned.call_args.kwargs["json"]
        self.assertIn("blocks", payload)

    @patch("core.http.request_pinned")
    def test_legacy_delivery_rows_default_to_auto_and_keep_standard_envelope(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(url="https://example.com/hook")
        event = Event.objects.create(
            model=self.asset_ct,
            object_id=self.asset.pk,
            action=Event.ACTION_UPDATE,
            data={"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            tenant_id=self.tenant.pk,
        )
        # A pre-0011 row: no target_payload_format was snapshotted, so the
        # column default ("auto") applies and host detection decides.
        delivery = WebhookDelivery._base_manager.create(
            endpoint=endpoint,
            event=event,
            tenant=self.tenant,
            delivery_id="11111111-1111-1111-1111-111111111111",
            status=WebhookDelivery.STATUS_PENDING,
            target_url=endpoint.url,
            target_http_method="POST",
            target_headers={},
            target_secret="",
            target_enabled=True,
            target_tenant_id=endpoint.tenant_id,
            target_retry_count=0,
            target_retry_backoff=0,
        )
        self.assertEqual(delivery.target_payload_format, "auto")
        from extras.tasks.webhooks import WebhookDeliveryAssertions

        send_webhook_task(
            assertions=WebhookDeliveryAssertions(
                delivery_pk=delivery.pk,
                delivery_id=delivery.delivery_id,
                webhook_endpoint_id=endpoint.pk,
                event_id=event.pk,
                tenant_id=self.tenant.pk,
                test_send=False,
            ),
            attempt=0,
        )
        body = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(set(body), V1_ENVELOPE_MEMBERS)

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    @patch("core.http.request_pinned")
    def test_redelivery_replays_the_snapshotted_format(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(payload_format="teams")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        original = WebhookDelivery._base_manager.get(event=event)
        request_pinned.reset_mock()

        redelivery = redeliver_webhook_delivery(original.pk, actor_id=self.actor.pk)
        self.assertEqual(redelivery.target_payload_format, "teams")
        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"type", "attachments"})

    @patch("core.http.request_pinned")
    def test_test_send_uses_synthetic_sample_without_real_tenant_data(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(payload_format="slack")

        delivery = send_webhook_test(endpoint.pk)
        self.assertEqual(delivery.target_payload_format, "slack")

        payload = request_pinned.call_args.kwargs["json"]
        rendered = json.dumps(payload, default=str)
        self.assertIn("ITAMbox webhook sample object", rendered)
        self.assertNotIn("AST-00042", rendered)
        self.assertNotIn("ThinkPad", rendered)
        # The synthetic sample carries no deep link.
        self.assertNotIn("actions", [block["type"] for block in payload["blocks"]])

    @patch("core.http.request_pinned")
    def test_cross_tenant_snapshot_fails_closed_for_chat_delivery(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint(payload_format="slack")
        foreign_event = Event.objects.create(
            model=self.asset_ct,
            object_id=self.asset.pk,
            action=Event.ACTION_UPDATE,
            data={"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot={"object": {"id": self.asset.pk, "display": "foreign"}, "changes": {}},
            tenant_id=self.other_tenant.pk,
        )
        delivery = WebhookDelivery._base_manager.create(
            endpoint=endpoint,
            event=foreign_event,
            tenant=self.tenant,
            delivery_id="22222222-2222-2222-2222-222222222222",
            status=WebhookDelivery.STATUS_PENDING,
            target_url=endpoint.url,
            target_http_method="POST",
            target_headers={},
            target_secret="",
            target_enabled=True,
            target_tenant_id=endpoint.tenant_id,
            target_retry_count=0,
            target_retry_backoff=0,
            target_payload_format="slack",
        )
        from extras.tasks.webhooks import WebhookDeliveryAssertions

        result = send_webhook_task(
            assertions=WebhookDeliveryAssertions(
                delivery_pk=delivery.pk,
                delivery_id=delivery.delivery_id,
                webhook_endpoint_id=endpoint.pk,
                event_id=foreign_event.pk,
                tenant_id=self.tenant.pk,
                test_send=False,
            ),
            attempt=0,
        )
        request_pinned.assert_not_called()
        self.assertFalse(result)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, WebhookDelivery.STATUS_DEAD)


class ChatFormatSurfaceTests(ChatFormatFixtureMixin, TransactionTestCase):
    """Form and API surface for the new fields."""

    def setUp(self):
        super().setUp()
        self.make_fixtures()
        set_current_user(self.actor)
        set_current_tenant(self.tenant)

    def tearDown(self):
        set_current_tenant(None)
        set_current_membership(None)
        set_current_user(None)
        super().tearDown()

    def test_endpoint_form_exposes_payload_format_and_drops_legacy_preset(self):
        form = WebhookEndpointForm()
        self.assertIn("payload_format", form.fields)
        self.assertIn("payload_profile", form.fields)
        self.assertNotIn("payload_preset", form.fields)

    def test_endpoint_form_saves_payload_format(self):
        form = WebhookEndpointForm(
            data={
                "name": "Form endpoint",
                "url": "https://example.com/hook",
                "http_method": "POST",
                "headers": "{}",
                "payload_format": "teams",
                "payload_profile": "metadata",
                "secret": "",
                "enabled": "on",
                "retry_count": 0,
                "retry_backoff": 0,
                "tenant": str(self.tenant.pk),
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        endpoint = form.save()
        self.assertEqual(endpoint.payload_format, "teams")
        self.assertEqual(endpoint.tenant_id, self.tenant.pk)

    def test_serializers_expose_the_format_fields(self):
        from rest_framework.test import APIRequestFactory

        endpoint = self.make_endpoint(payload_format="slack")
        request = APIRequestFactory().get("/api/extras/webhook-endpoints/")
        data = WebhookEndpointSerializer(endpoint, context={"request": request}).data
        self.assertEqual(data["payload_format"], "slack")
        self.assertIn("payload_format_display", data)

        delivery = WebhookDelivery._base_manager.create(
            endpoint=endpoint,
            tenant=self.tenant,
            delivery_id="33333333-3333-3333-3333-333333333333",
            status=WebhookDelivery.STATUS_PENDING,
            target_url=endpoint.url,
            target_payload_format="slack",
        )
        data = WebhookDeliverySerializer(delivery).data
        self.assertEqual(data["target_payload_format"], "slack")
        self.assertIn("target_payload_format_display", data)


class NotificationChannelMetadataTests(SimpleTestCase):
    """send_notification_to_channel metadata path (AlertRule chat cards)."""

    def _channel(self, channel_type):
        return SimpleNamespace(
            channel_type=channel_type,
            config={"webhook_url": "https://example.com/hook"},
            tenant_id=7,
            name="chan",
        )

    @patch("core.http.request_pinned")
    def test_slack_channel_renders_metadata_facts_and_deep_link(self, request_pinned):
        request_pinned.return_value = _response()
        result = send_notification_to_channel(
            self._channel("slack"),
            "Low stock",
            "Accessory X is below threshold",
            metadata={
                "severity": "critical",
                "deep_link_url": "https://itam.example.com/inventory/accessories/3/",
                "facts": {"Rule": "Low stock accessories", "Tenant": "acmi"},
            },
        )
        self.assertTrue(result)
        payload = request_pinned.call_args.kwargs["json"]
        rendered = json.dumps(payload)
        self.assertIn("critical", rendered)
        self.assertIn("Low stock accessories", rendered)
        actions = next(block for block in payload["blocks"] if block["type"] == "actions")
        self.assertEqual(actions["elements"][0]["url"], "https://itam.example.com/inventory/accessories/3/")

    @patch("core.http.request_pinned")
    def test_teams_channel_renders_adaptive_card_with_metadata(self, request_pinned):
        request_pinned.return_value = _response()
        result = send_notification_to_channel(
            self._channel("teams"),
            "Low stock",
            "Accessory X is below threshold",
            metadata={"severity": "warning", "facts": {"Rule": "Low stock accessories"}},
        )
        self.assertTrue(result)
        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"type", "attachments"})
        card = payload["attachments"][0]["content"]
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        facts = {fact["title"]: fact["value"] for fact in fact_set["facts"]}
        self.assertEqual(facts["Severity"], "warning")
        self.assertEqual(facts["Rule"], "Low stock accessories")
        self.assertNotIn("actions", card)

    @patch("core.http.request_pinned")
    def test_invalid_metadata_is_ignored_backward_compatibly(self, request_pinned):
        request_pinned.return_value = _response()
        result = send_notification_to_channel(
            self._channel("slack"),
            "subject",
            "body",
            metadata={"severity": 42, "facts": "not-a-mapping", "deep_link_url": 7},
        )
        self.assertTrue(result)
        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(payload["text"], "subject — body")
        self.assertNotIn("actions", [block["type"] for block in payload["blocks"]])

    @patch("core.http.request_pinned")
    def test_call_without_metadata_still_delivers(self, request_pinned):
        request_pinned.return_value = _response()
        result = send_notification_to_channel(self._channel("teams"), "subject", "body")
        self.assertTrue(result)
        payload = request_pinned.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"type", "attachments"})
