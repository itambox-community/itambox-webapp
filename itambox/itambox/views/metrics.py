import hmac

from django.apps import apps
from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse
from django.views.decorators.http import require_GET
from django_q.models import OrmQ

from itambox.metrics import render_http_metrics


def _bearer_token_matches(request):
    configured = str(getattr(settings, "METRICS_TOKEN", "") or "")
    if not configured:
        return False
    header = request.META.get("HTTP_AUTHORIZATION", "")
    scheme, _, credentials = header.partition(" ")
    if scheme.lower() != "bearer" or not credentials:
        return False
    return hmac.compare_digest(credentials.strip().encode("utf-8"), configured.encode("utf-8"))


def _is_authorized(request):
    if _bearer_token_matches(request):
        return True
    user = getattr(request, "user", None)
    return bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False))


def _render_gauge(name, help_text, value):
    return [
        f"# HELP {name} {help_text}",
        f"# TYPE {name} gauge",
        f"{name} {int(value)}",
    ]


@require_GET
def metrics(request):
    """Optional Prometheus scrape endpoint.

    Disabled by default (404). When enabled it fails closed: requests must
    carry the configured bearer token or come from an authenticated superuser
    session, and unauthenticated requests are never served.
    """
    if not getattr(settings, "METRICS_ENABLED", False):
        return HttpResponse(status=404)
    if not _is_authorized(request):
        return HttpResponse(status=403)

    WebhookDelivery = apps.get_model("extras", "WebhookDelivery")
    ScheduledReport = apps.get_model("extras", "ScheduledReport")
    ReportGenerationArchive = apps.get_model("extras", "ReportGenerationArchive")

    # unscoped: system-wide operational metrics aggregate failed webhook deliveries across all tenants
    failed_webhook_deliveries = WebhookDelivery._base_manager.filter(status=WebhookDelivery.STATUS_FAILED).count()
    # unscoped: system-wide operational metrics aggregate failed report deliveries across all tenants
    failed_report_deliveries = (
        ReportGenerationArchive._base_manager.filter(Q(delivery_status="failed") | Q(status="failed")).count()
        + ScheduledReport._base_manager.filter(last_status="failed").count()
    )

    lines = render_http_metrics()
    lines.extend(_render_gauge("itambox_queue_depth", "Number of queued background tasks.", OrmQ.objects.count()))
    lines.extend(
        _render_gauge(
            "itambox_webhook_deliveries_failed_total",
            "Number of failed webhook deliveries.",
            failed_webhook_deliveries,
        )
    )
    lines.extend(
        _render_gauge(
            "itambox_report_deliveries_failed_total",
            "Number of failed report deliveries.",
            failed_report_deliveries,
        )
    )
    body = "\n".join(lines) + "\n"
    return HttpResponse(body, content_type="text/plain; version=0.0.4; charset=utf-8")
