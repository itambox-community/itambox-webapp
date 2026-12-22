import json
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from django.views.generic import View
from django_q.tasks import async_task

from core.events import send_notification_to_channel
from core.managers import Scope, get_current_tenant
from extras.filters import (
    AlertLogFilterSet,
    AlertRuleFilterSet,
    NotificationChannelFilterSet,
)
from extras.forms import (
    AlertLogFilterForm,
    AlertRuleFilterForm,
    AlertRuleForm,
    NotificationChannelFilterForm,
    NotificationChannelForm,
)
from extras.models import (
    AlertLog,
    AlertRule,
    NotificationChannel,
)
from extras.tables import (
    AlertLogTable,
    AlertRuleTable,
    NotificationChannelTable,
)
from itambox.views.generic import (
    ObjectBulkDeleteView,
    ObjectDeleteView,
    ObjectDetailView,
    ObjectEditView,
    ObjectListView,
)
from itambox.views.generic.service_views import SimplePostView
from itambox.views.generic.utils import safe_return_url

logger = logging.getLogger(__name__)


@method_decorator(login_required, name="dispatch")
class AlertRuleListView(ObjectListView):
    queryset = AlertRule.objects.all()
    filterset = AlertRuleFilterSet
    filterset_form = AlertRuleFilterForm
    table = AlertRuleTable
    template_name = "core/alerts/alert_rule_list.html"
    action_buttons = ("add",)

    def get_breadcrumbs(self):
        return [(reverse("dashboard"), _("Dashboard")), (None, _("Alert Rules"))]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Alert Rules")
        return context


@method_decorator(login_required, name="dispatch")
class AlertRuleDetailView(ObjectDetailView):
    queryset = AlertRule.objects.all()
    template_name = "core/alerts/alert_rule_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        obj = self.get_object()
        context["title"] = _("Alert Rule: %(name)s") % {"name": obj.name}
        logs = AlertLog.objects.for_scope(Scope.current()).filter(rule=obj)
        context["channels"] = NotificationChannel.objects.for_scope(Scope.current()).filter(alert_rules=obj)
        context["logs"] = logs
        context["logs_count"] = logs.count()
        context["active_logs_count"] = logs.filter(status=AlertLog.STATUS_ACTIVE).count()
        return context


@method_decorator(login_required, name="dispatch")
class AlertRuleCreateView(ObjectEditView):
    queryset = AlertRule.objects.all()
    model_form = AlertRuleForm
    template_name = "core/alerts/alert_rule_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Create Alert Rule")
        return context


@method_decorator(login_required, name="dispatch")
class AlertRuleUpdateView(ObjectEditView):
    queryset = AlertRule.objects.all()
    model_form = AlertRuleForm
    template_name = "core/alerts/alert_rule_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Edit Alert Rule: %(name)s") % {"name": self.object.name}
        return context


@method_decorator(login_required, name="dispatch")
class AlertRuleDeleteView(ObjectDeleteView):
    queryset = AlertRule.objects.all()
    template_name = "core/alerts/alert_rule_confirm_delete.html"


class AlertRuleBulkDeleteView(ObjectBulkDeleteView):
    queryset = AlertRule.objects.all()


class AlertRuleRunNowView(SimplePostView):
    """Evaluate a single alert rule immediately, on demand.

    The evaluation is enqueued as a background task rather than run inline:
    run_alert_rule_now() deliberately clears the tenant, membership and current-
    user contextvars without restoring them (it is designed to run standalone in
    a worker), so running it inside the request would contaminate the request's
    context for the remainder of the response.
    """

    queryset = AlertRule.objects.all()
    permission_required = ("extras.change_alertrule",)

    def perform_action(self, rule, request):
        rule_id = rule.pk
        async_task("extras.tasks.alerts.run_alert_rule_now", rule_id)
        return {"message": "Evaluation queued for '%s'. New alerts will appear shortly." % rule.name}

    def get_success_redirect(self, obj, result):
        return redirect(
            safe_return_url(
                self.request,
                self.request.POST.get("return_url"),
                reverse("extras:alertrule_detail", kwargs={"pk": obj.pk}),
            )
        )


@method_decorator(login_required, name="dispatch")
class AlertLogListView(ObjectListView):
    queryset = (
        AlertLog.objects.filter(tenant__isnull=False).select_related("rule", "content_type").order_by("-created_at")
    )
    table = AlertLogTable
    template_name = "core/alerts/alert_list.html"
    action_buttons = ()
    filterset = AlertLogFilterSet
    filterset_form = AlertLogFilterForm

    def get_breadcrumbs(self):
        return [(reverse("dashboard"), _("Dashboard")), (None, _("Alerts Center"))]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Alerts Center")

        current_tenant = get_current_tenant()

        scope = Scope.current()
        active_qs = AlertLog.objects.for_scope(scope).filter(tenant__isnull=False, status=AlertLog.STATUS_ACTIVE)
        acknowledged_qs = AlertLog.objects.for_scope(scope).filter(
            tenant__isnull=False, status=AlertLog.STATUS_ACKNOWLEDGED
        )

        if current_tenant:
            active_qs = active_qs.filter(tenant=current_tenant)
            acknowledged_qs = acknowledged_qs.filter(tenant=current_tenant)

        context["active_alerts_count"] = active_qs.count()
        context["acknowledged_alerts_count"] = acknowledged_qs.count()
        return context


class _TenantBoundAlertActionMixin:
    # Keep superuser single-alert mutations fail-closed without an active tenant.

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.user.is_superuser and get_current_tenant() is None:
            return queryset.none()
        return queryset


class AlertAcknowledgeView(_TenantBoundAlertActionMixin, SimplePostView):
    queryset = AlertLog.objects.filter(tenant__isnull=False)
    permission_required = ("extras.change_alertlog",)

    def perform_action(self, alert, request):
        if alert.status == AlertLog.STATUS_ACTIVE:
            alert.status = AlertLog.STATUS_ACKNOWLEDGED
            alert.acknowledged_by = request.user
            alert.save(update_fields=["status", "acknowledged_by"])
        return {"message": "Alert '%s' acknowledged." % alert.subject}

    def get_success_redirect(self, obj, result):
        return redirect(
            safe_return_url(
                self.request,
                self.request.POST.get("return_url"),
                reverse("extras:alertlog_list"),
            )
        )


class AlertResolveView(_TenantBoundAlertActionMixin, SimplePostView):
    queryset = AlertLog.objects.filter(tenant__isnull=False)
    permission_required = ("extras.change_alertlog",)

    def perform_action(self, alert, request):
        if alert.status in [AlertLog.STATUS_ACTIVE, AlertLog.STATUS_ACKNOWLEDGED]:
            alert.status = AlertLog.STATUS_RESOLVED
            alert.resolved_by = request.user
            alert.resolved_at = timezone.now()
            alert.save(update_fields=["status", "resolved_by", "resolved_at"])
        return {"message": "Alert '%s' marked as resolved." % alert.subject}

    def get_success_redirect(self, obj, result):
        return redirect(
            safe_return_url(
                self.request,
                self.request.POST.get("return_url"),
                reverse("extras:alertlog_list"),
            )
        )


class _BulkAlertActionView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """Apply a status transition to many AlertLogs selected in the Alert Center.

    Reads the checked ``pk`` list (gathered by batch-actions.ts) and transitions
    eligible logs. Tenant-scoped: AlertLog.objects only exposes the current
    tenant's logs, so a user can never act on another tenant's alerts.
    """

    permission_required = ("extras.change_alertlog",)
    hx_trigger = "tableRefreshRequired"
    eligible_statuses = ()

    def apply(self, queryset, user):
        raise NotImplementedError

    def success_message(self, count):
        raise NotImplementedError

    def post(self, request, *args, **kwargs):
        pks = request.POST.getlist("pk")
        return_url = safe_return_url(request, request.POST.get("return_url"), reverse("extras:alertlog_list"))

        if not pks:
            return self._respond(request, gettext("No alerts selected."), "warning", return_url)

        try:
            unique_pks = {int(value) for value in pks}
        except (TypeError, ValueError):
            unique_pks = set()
        with transaction.atomic():
            locked_qs = (
                AlertLog.objects.for_scope(Scope.current()).select_for_update().filter(pk__in=unique_pks).order_by("pk")
            )
            # A null-tenant row marked unresolved is never safe to mutate,
            # including for superusers: reconciliation has not established an
            # owner, so bulk actions must fail closed rather than guess.
            locked_qs = locked_qs.exclude(tenant__isnull=True, tenant_resolution_status="unresolved")
            current_tenant = get_current_tenant()
            if request.user.is_superuser and current_tenant is None:
                # Scope.SYSTEM intentionally gives superusers a global
                # queryset without a tenant pin. A bulk mutation must never use
                # that global path: without an active tenant, fail closed.
                locked_qs = locked_qs.none()
            elif not request.user.is_superuser:
                locked_qs = locked_qs.filter(tenant__isnull=False)
            locked_alerts = list(locked_qs)
            # Materialize the locked rows before comparing the selection. Django
            # strips FOR UPDATE from aggregate COUNT queries, so COUNT() cannot
            # prove all-or-safe semantics under READ COMMITTED.
            if not unique_pks or len(locked_alerts) != len(unique_pks):
                return self._respond(
                    request,
                    gettext("The selection contains an alert that is not accessible in the active tenant."),
                    "danger",
                    return_url,
                )
            eligible = locked_alerts
            if self.eligible_statuses:
                eligible = [alert for alert in locked_alerts if alert.status in self.eligible_statuses]
            count = self.apply(eligible, request.user)
        return self._respond(request, self.success_message(count), "success", return_url)

    def _respond(self, request, message, level, return_url):
        if getattr(request, "htmx", False):
            resp = HttpResponse(status=204)
            resp["HX-Trigger"] = json.dumps(
                {
                    self.hx_trigger: None,
                    "showMessage": {"message": message, "level": level},
                }
            )
            return resp
        # Django messages has no Bootstrap-style ``danger`` helper.
        if level == "danger":
            level = "error"
        getattr(messages, level)(request, message)
        return redirect(return_url)


class AlertBulkAcknowledgeView(_BulkAlertActionView):
    eligible_statuses = (AlertLog.STATUS_ACTIVE,)

    def apply(self, queryset, user):
        count = 0
        for alert in queryset:
            alert.status = AlertLog.STATUS_ACKNOWLEDGED
            alert.acknowledged_by = user
            alert.save(update_fields=["status", "acknowledged_by"])
            count += 1
        return count

    def success_message(self, count):
        return ngettext("%(count)s alert acknowledged.", "%(count)s alerts acknowledged.", count) % {"count": count}


class AlertBulkResolveView(_BulkAlertActionView):
    eligible_statuses = (AlertLog.STATUS_ACTIVE, AlertLog.STATUS_ACKNOWLEDGED)

    def apply(self, queryset, user):
        count = 0
        for alert in queryset:
            alert.status = AlertLog.STATUS_RESOLVED
            alert.resolved_by = user
            alert.resolved_at = timezone.now()
            alert.save(update_fields=["status", "resolved_by", "resolved_at"])
            count += 1
        return count

    def success_message(self, count):
        return ngettext("%(count)s alert resolved.", "%(count)s alerts resolved.", count) % {"count": count}


@method_decorator(login_required, name="dispatch")
class NotificationChannelListView(ObjectListView):
    queryset = NotificationChannel.objects.all()
    filterset = NotificationChannelFilterSet
    filterset_form = NotificationChannelFilterForm
    table = NotificationChannelTable
    template_name = "core/alerts/notificationchannel_list.html"
    action_buttons = ("add",)

    def get_breadcrumbs(self):
        return [(reverse("dashboard"), _("Dashboard")), (None, _("Notification Channels"))]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Notification Channels")
        return context


@method_decorator(login_required, name="dispatch")
class NotificationChannelCreateView(ObjectEditView):
    queryset = NotificationChannel.objects.all()
    model_form = NotificationChannelForm
    template_name = "core/alerts/notificationchannel_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Create Notification Channel")
        return context


@method_decorator(login_required, name="dispatch")
class NotificationChannelUpdateView(ObjectEditView):
    queryset = NotificationChannel.objects.all()
    model_form = NotificationChannelForm
    template_name = "core/alerts/notificationchannel_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Edit Notification Channel: %(name)s") % {"name": self.object.name}
        return context


@method_decorator(login_required, name="dispatch")
class NotificationChannelDeleteView(ObjectDeleteView):
    queryset = NotificationChannel.objects.all()
    template_name = "core/alerts/notificationchannel_confirm_delete.html"


class NotificationChannelBulkDeleteView(ObjectBulkDeleteView):
    queryset = NotificationChannel.objects.all()


class NotificationChannelTestView(SimplePostView):
    """Send a test notification through a channel and report success/failure inline."""

    queryset = NotificationChannel.objects.all()
    permission_required = ("extras.change_notificationchannel",)

    def perform_action(self, channel, request):

        ok = send_notification_to_channel(
            channel,
            subject=str(_("ITAMbox Test Notification")),
            body=_("This is a test message sent to channel '%(name)s' (%(type)s).")
            % {
                "name": channel.name,
                "type": channel.get_channel_type_display(),
            },
        )
        if ok:
            return {"message": "Test notification sent successfully via '%s'." % channel.name}
        raise Exception("Channel '%s' returned a delivery failure." % channel.name)

    def get_success_redirect(self, obj, result):
        return redirect(reverse("extras:notificationchannel_list"))
