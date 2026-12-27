"""Tests for webhook target host detection and payload format resolution (#1259 PR 3)."""

from django.test import SimpleTestCase

from core.http import resolve_payload_format, webhook_target_kind


class WebhookTargetKindTests(SimpleTestCase):
    def test_slack_hosts(self):
        self.assertEqual(webhook_target_kind("https://hooks.slack.com/services/T/B/X"), "slack")

    def test_teams_incoming_webhook_hosts(self):
        self.assertEqual(webhook_target_kind("https://tenant.webhook.office.com/webhookb2/x"), "teams")
        self.assertEqual(webhook_target_kind("https://webhook.office.com/webhook/x"), "teams")
        self.assertEqual(webhook_target_kind("https://outlook.office.com/webhook/x"), "teams")
        self.assertIsNone(webhook_target_kind("https://outlook.office.com/other/x"))

    def test_teams_workflows_power_automate_hosts(self):
        self.assertEqual(
            webhook_target_kind(
                "https://prod-00.westeurope.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke"
            ),
            "teams",
        )
        self.assertEqual(
            webhook_target_kind(
                "https://default.environment.api.powerplatform.com/powerautomate/automations/direct/workflows/id"
            ),
            "teams",
        )
        self.assertEqual(
            webhook_target_kind("https://eu.environment.api.powerplatform.com/x"),
            "teams",
        )
        # A logic app host without the workflows path segment is not a Teams target.
        self.assertIsNone(webhook_target_kind("https://prod-00.westeurope.logic.azure.com/other/path"))

    def test_host_lookalikes_are_not_misclassified(self):
        self.assertIsNone(webhook_target_kind("https://evil.example/hooks.slack.com"))
        self.assertIsNone(webhook_target_kind("https://hooks.slack.com.evil.example/services/x"))
        self.assertIsNone(webhook_target_kind("https://webhook.office.com.evil.example/x"))
        self.assertIsNone(webhook_target_kind("https://notlogic.azure.com/workflows/x"))
        self.assertIsNone(webhook_target_kind("https://example.com/workflows/x"))

    def test_unknown_hosts_return_none(self):
        self.assertIsNone(webhook_target_kind("https://itam.example.com/hook"))
        self.assertIsNone(webhook_target_kind("http://8.8.8.8/hook"))


class ResolvePayloadFormatTests(SimpleTestCase):
    def test_explicit_formats_win_over_host_detection(self):
        self.assertEqual(resolve_payload_format("standard", "https://hooks.slack.com/services/x"), "standard")
        self.assertEqual(resolve_payload_format("slack", "https://itam.example.com/hook"), "slack")
        self.assertEqual(resolve_payload_format("teams", "https://itam.example.com/hook"), "teams")

    def test_auto_falls_back_to_host_detection(self):
        self.assertEqual(resolve_payload_format("auto", "https://hooks.slack.com/services/x"), "slack")
        self.assertEqual(resolve_payload_format("auto", "https://tenant.webhook.office.com/webhookb2/x"), "teams")
        self.assertEqual(
            resolve_payload_format("auto", "https://prod-00.westeurope.logic.azure.com/workflows/abc/triggers/manual"),
            "teams",
        )

    def test_auto_and_unknown_values_fail_closed_to_standard(self):
        self.assertEqual(resolve_payload_format("auto", "https://itam.example.com/hook"), "standard")
        self.assertEqual(resolve_payload_format("", "https://itam.example.com/hook"), "standard")
        self.assertEqual(resolve_payload_format("bogus", "https://itam.example.com/hook"), "standard")
        # Unrecognised values fall back to detection, never to a chat format
        # on their own; a chat host still detects as chat.
        self.assertEqual(resolve_payload_format(None, "https://hooks.slack.com/services/x"), "slack")
        self.assertEqual(resolve_payload_format("bogus", "https://hooks.slack.com/services/x"), "slack")
