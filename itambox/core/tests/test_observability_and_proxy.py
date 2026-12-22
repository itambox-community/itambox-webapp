"""Observability (JSON logging + Prometheus /metrics) and proxy/compose configuration."""

import json
import logging
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django_q.models import OrmQ

from core.context import _request_id, get_current_request_id, set_current_tenant
from core.tasks.context import TaskContext
from extras.models import ReportGenerationArchive, ReportTemplate, ScheduledReport, WebhookDelivery
from itambox.logging_filters import RequestIDFilter
from itambox.logging_formatters import JsonLogFormatter
from itambox.metrics import reset_http_metrics
from itambox.middleware import CurrentUserMiddleware
from organization.models import Tenant

User = get_user_model()

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _record(message="hello", level=logging.INFO, exc_info=None):
    return logging.LogRecord("itambox.test.observability", level, __file__, 1, message, (), exc_info)


class JsonLoggingTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Logging Tenant", slug="logging-tenant")

    def test_json_formatter_emits_single_line_with_request_and_tenant_context(self):
        request_id = uuid.uuid4()
        token = _request_id.set(request_id)
        self.addCleanup(_request_id.reset, token)
        set_current_tenant(self.tenant)
        self.addCleanup(set_current_tenant, None)

        record = _record("structured message")
        self.assertTrue(RequestIDFilter().filter(record))
        output = JsonLogFormatter().format(record)

        self.assertNotIn("\n", output)
        payload = json.loads(output)
        self.assertEqual(payload["level"], "INFO")
        self.assertEqual(payload["logger"], "itambox.test.observability")
        self.assertEqual(payload["message"], "structured message")
        self.assertEqual(payload["request_id"], str(request_id))
        self.assertEqual(payload["tenant_id"], self.tenant.pk)
        self.assertTrue(payload["timestamp"].endswith("Z"))
        datetime.fromisoformat(payload["timestamp"])
        self.assertNotIn("exc_info", payload)

    def test_json_formatter_defaults_without_request_context_and_includes_exception(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            exc_info = sys.exc_info()

        record = _record("failed", level=logging.ERROR, exc_info=exc_info)
        RequestIDFilter().filter(record)
        payload = json.loads(JsonLogFormatter().format(record))

        self.assertEqual(payload["request_id"], "-")
        self.assertEqual(payload["tenant_id"], "-")
        self.assertEqual(payload["level"], "ERROR")
        self.assertIn("RuntimeError: boom", payload["exc_info"])
        self.assertIn("Traceback", payload["exc_info"])

    def test_http_request_populates_request_id_in_log_records(self):
        records = []

        def view(_request):
            record = _record("inside request")
            RequestIDFilter().filter(record)
            records.append(record)
            return HttpResponse("ok")

        request = RequestFactory().get("/health/")
        request.user = AnonymousUser()
        set_current_tenant(self.tenant)
        self.addCleanup(set_current_tenant, None)

        CurrentUserMiddleware(view)(request)

        self.assertEqual(len(records), 1)
        payload = json.loads(JsonLogFormatter().format(records[0]))
        self.assertNotEqual(payload["request_id"], "-")
        uuid.UUID(payload["request_id"])
        self.assertEqual(payload["tenant_id"], self.tenant.pk)

    def test_task_context_populates_request_id_and_tenant_in_log_records(self):
        with TaskContext(tenant_id=self.tenant.pk, user_id=None, operation="test.logging"):
            record = _record("inside task")
            RequestIDFilter().filter(record)
            payload = json.loads(JsonLogFormatter().format(record))
            self.assertNotEqual(get_current_request_id(), None)
            self.assertNotEqual(payload["request_id"], "-")
            uuid.UUID(payload["request_id"])
            self.assertEqual(payload["tenant_id"], self.tenant.pk)

        self.assertIsNone(get_current_request_id())


class MetricsEndpointTests(TestCase):
    def setUp(self):
        reset_http_metrics()

    def tearDown(self):
        reset_http_metrics()

    def _create_failed_deliveries(self):
        WebhookDelivery.objects.create(
            delivery_id=str(uuid.uuid4()),
            status=WebhookDelivery.STATUS_FAILED,
        )
        template = ReportTemplate.objects.create(
            name="Metrics Failed Report Template",
            report_type=ReportTemplate.REPORT_TYPE_ASSET_SUMMARY,
        )
        schedule = ScheduledReport.objects.create(
            name="Metrics Failed Report Schedule",
            report=template,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
        )
        ReportGenerationArchive.objects.create(
            scheduled_report=schedule,
            format=ScheduledReport.FORMAT_HTML,
            status="success",
            delivery_status="failed",
        )

    @override_settings(METRICS_ENABLED=False)
    def test_disabled_by_default_returns_404(self):
        self.assertEqual(self.client.get("/metrics").status_code, 404)
        self.assertEqual(self.client.get("/metrics/").status_code, 404)

    @override_settings(METRICS_ENABLED=True, METRICS_TOKEN="metrics-secret")
    def test_enabled_requires_authentication_and_valid_token(self):
        self.assertIn(self.client.get("/metrics").status_code, (401, 403))
        self.assertEqual(self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer wrong").status_code, 403)
        self.assertEqual(self.client.get("/metrics", HTTP_AUTHORIZATION="Basic metrics-secret").status_code, 403)

    @override_settings(METRICS_ENABLED=True, METRICS_TOKEN="metrics-secret")
    def test_valid_bearer_token_returns_prometheus_text_metrics(self):
        self.client.get("/health/")
        OrmQ.objects.create(key="metrics-key", payload="payload", lock=timezone.now())
        self._create_failed_deliveries()

        response = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer metrics-secret")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; version=0.0.4; charset=utf-8")
        body = response.content.decode()
        self.assertIn("itambox_http_requests_total", body)
        self.assertIn('itambox_http_requests_total{method="GET",status_class="2xx"}', body)
        self.assertIn("itambox_http_request_duration_seconds_bucket", body)
        self.assertIn("itambox_http_request_duration_seconds_sum", body)
        self.assertIn("itambox_http_request_duration_seconds_count", body)
        self.assertRegex(body, re.compile(r"^itambox_queue_depth 1$", re.M))
        self.assertRegex(body, re.compile(r"^itambox_webhook_deliveries_failed_total 1$", re.M))
        self.assertRegex(body, re.compile(r"^itambox_report_deliveries_failed_total 1$", re.M))

    @override_settings(METRICS_ENABLED=True, METRICS_TOKEN="")
    def test_authenticated_superuser_session_allowed(self):
        superuser = User.objects.create_superuser(
            username="metrics-superuser",
            email="metrics-superuser@example.com",
            password="pw",
        )
        self.client.force_login(superuser)

        response = self.client.get("/metrics")

        self.assertEqual(response.status_code, 200)
        self.assertIn("itambox_queue_depth", response.content.decode())

    @override_settings(METRICS_ENABLED=True, METRICS_TOKEN="")
    def test_authenticated_non_superuser_session_rejected(self):
        user = User.objects.create_user(username="metrics-user", password="pw")
        self.client.force_login(user)

        response = self.client.get("/metrics")

        self.assertEqual(response.status_code, 403)


class ComposeAndEnvConfigurationTests(SimpleTestCase):
    def test_valkey_requires_authentication_and_healthcheck_uses_env_secret(self):
        compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

        self.assertIn("--requirepass", compose)
        self.assertIn("${ITAMBOX_VALKEY_PASSWORD:?set ITAMBOX_VALKEY_PASSWORD in .env}", compose)
        self.assertIn("redis://:${ITAMBOX_VALKEY_PASSWORD", compose)
        self.assertIn("@valkey:6379/1", compose)
        self.assertIn("REDISCLI_AUTH", compose)
        self.assertNotIn("valkey-cli -a", compose)
        self.assertIn("ITAMBOX_VALKEY_PASSWORD", env_example)
        self.assertIn("ITAMBOX_TRUST_PROXY_HEADERS", compose)
        self.assertIn("ITAMBOX_TRUST_PROXY_HEADERS", env_example)
        self.assertIn("ITAMBOX_LOG_FORMAT", env_example)
        self.assertIn("ITAMBOX_METRICS_ENABLED", env_example)
        self.assertIn("ITAMBOX_METRICS_TOKEN", env_example)

    def test_container_images_remain_digest_pinned(self):
        compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        images = re.findall(r"^\s*image:\s*(\S+)", compose, re.M)
        self.assertTrue(images)
        for image in images:
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
