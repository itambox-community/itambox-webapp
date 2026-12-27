"""Install-wide integration configuration views (#1258 WP3).

The requisition auto-approval thresholds are the one install-wide config type:
they carry no tenant, so management is restricted to platform superusers and
every change is attributed to ``tenant=None`` (``changelog_global``). The
environment (``ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS``) stays
authoritative: pinned entries render read-only and refuse mutations with
``409 Conflict``.

This module deliberately imports only ``core``/framework modules: platform
presentation may not import domain models (architecture rule R-P2).
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View

from core import config_store
from core.config_diagnostics import record_test_result, run_diagnostics
from core.crypto import is_using_derived_encryption_key
from core.forms.integration_config_forms import RequisitionAutoApprovalForm
from core.managers import Scope
from core.models import TenantIntegrationConfig
from itambox.ratelimit import is_rate_limited

CONFIG_TYPE = config_store.CONFIG_REQUISITION_AUTO_APPROVAL
TEMPLATE = "core/integration_auto_approval.html"

#: Bound for the connection-test endpoint, mirroring the per-tenant views:
#: outbound probes are expensive, so each client IP gets a small budget.
TEST_RATE_LIMIT = 10
TEST_RATE_PERIOD = 60


class IntegrationAutoApprovalBaseView(LoginRequiredMixin, UserPassesTestMixin, View):
    """Superuser-only base resolving the install-wide auto-approval state."""

    def test_func(self):
        return bool(self.request.user.is_superuser)

    @cached_property
    def resolved(self):
        return config_store.resolve_global(CONFIG_TYPE)

    @cached_property
    def row(self):
        return (
            TenantIntegrationConfig.objects.for_scope(Scope.current())
            .filter(config_type=CONFIG_TYPE, tenant__isnull=True)
            .first()
        )

    def page_context(self, *, form=None, error=None):
        data = self.resolved.data if isinstance(self.resolved.data, dict) else {}
        return {
            "resolved": self.resolved,
            "row": self.row,
            "form": form,
            "error": error,
            "thresholds": data,
            "encryption_warning": is_using_derived_encryption_key(),
            "test_url": reverse("integration_auto_approval_test"),
        }

    def env_conflict_response(self, request):
        message = _(
            "This configuration is managed by the environment (%(setting)s) and is read-only. "
            "Remove the environment entry to manage it here."
        ) % {"setting": self.resolved.env_setting or _("the environment")}
        return render(request, TEMPLATE, self.page_context(error=message), status=409)


class IntegrationAutoApprovalView(IntegrationAutoApprovalBaseView):
    """Edit the install-wide requisition auto-approval thresholds."""

    def get(self, request):
        if self.resolved.read_only:
            return render(request, TEMPLATE, self.page_context())
        form = RequisitionAutoApprovalForm(
            row=self.row, user=request.user, cancel_url=reverse("integration_auto_approval")
        )
        return render(request, TEMPLATE, self.page_context(form=form))

    def post(self, request):
        if self.resolved.read_only:
            return self.env_conflict_response(request)
        form = RequisitionAutoApprovalForm(
            data=request.POST,
            row=self.row,
            user=request.user,
            cancel_url=reverse("integration_auto_approval"),
        )
        if not form.is_valid():
            return render(request, TEMPLATE, self.page_context(form=form))
        row = self.row or TenantIntegrationConfig(tenant=None, config_type=CONFIG_TYPE)
        form.apply_to_row(row)
        try:
            row.full_clean()
        except ValidationError as exc:
            form.add_error(None, exc.messages)
            return render(request, TEMPLATE, self.page_context(form=form))
        row.save()
        messages.success(request, _("Requisition auto-approval configuration saved."))
        return redirect("integration_auto_approval")


class IntegrationAutoApprovalTestView(IntegrationAutoApprovalBaseView):
    """POST-only HTMX dry-run test for the auto-approval thresholds."""

    def post(self, request):
        if is_rate_limited(
            request,
            key_suffix="integration_test_global_requisition_auto_approval",
            limit=TEST_RATE_LIMIT,
            period=TEST_RATE_PERIOD,
        ):
            return HttpResponse(
                _("Too many requests. Please try again in a minute."),
                status=429,
                content_type="text/plain",
            )
        payload, draft = self.test_payload(request)
        result = run_diagnostics(CONFIG_TYPE, payload, actor_id=request.user.pk)
        recorded = False
        if self.row is not None and not self.resolved.read_only and not draft:
            record_test_result(self.row, result)
            recorded = True
        return render(
            request,
            "integrations/_test_results.html",
            {
                "result": result,
                "recorded": recorded,
                "config_label": _("Requisition Auto-Approval"),
                "tenant": None,
            },
        )

    def test_payload(self, request):
        """The submitted thresholds, or the stored/resolved configuration when empty.

        Returns ``(payload, draft)``; a draft (typed values that differ from
        the saved row) is tested in memory but never persisted as a result.
        """
        form = RequisitionAutoApprovalForm(data=request.POST, row=self.row, user=self.request.user)
        if request.POST and form.is_valid():
            payload = form.build_payload()
            if self.row is None:
                return payload, True
            stored = self.row.settings_data if isinstance(self.row.settings_data, dict) else {}
            settings_data, _secrets = config_store.split_secrets(CONFIG_TYPE, payload)
            return payload, settings_data != stored
        if self.row is not None and not self.resolved.read_only:
            return dict(self.row.settings_data) if isinstance(self.row.settings_data, dict) else {}, False
        data = self.resolved.data if isinstance(self.resolved.data, dict) else {}
        settings_data, _secrets = config_store.split_secrets(CONFIG_TYPE, data)
        return settings_data, False
