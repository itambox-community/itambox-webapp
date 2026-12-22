"""Actionable offboarding endpoints on an AssetHolder detail page (#1255)."""

from __future__ import annotations

import csv
import io
import logging

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseServerError
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views import View

from core.context import get_current_request_id
from core.csv_utils import csv_safe
from core.managers import Scope
from core.reports import exporters as report_exporters
from itambox.views.generic.htmx_responses import error_response, is_htmx_request, success_response
from organization.forms.offboarding import (
    OffboardingBulkCheckInForm,
    OffboardingCustodyActionForm,
    OffboardingReclaimForm,
)
from organization.models import AssetHolder
from organization.services.offboarding import build_offboarding_export_data
from organization.services.offboarding_actions import (
    bulk_checkin_holder_assets,
    bulk_close_or_flag_holder_custody_receipts,
    bulk_reclaim_holder_seats,
)

logger = logging.getLogger(__name__)

CHECKIN_PERMISSION = "assets.change_asset"
LICENSE_RECLAIM_PERMISSION = "licenses.delete_licenseseatassignment"
SUBSCRIPTION_RECLAIM_PERMISSION = "subscriptions.delete_subscriptionassignment"
VIEW_CUSTODY_PERMISSION = "compliance.view_custodyreceipt"
CLOSE_CUSTODY_PERMISSION = "compliance.change_custodyreceipt"
FLAG_CUSTODY_PERMISSION = "extras.add_journalentry"
VIEW_HOLDER_PERMISSION = "organization.view_assetholder"
PDF_MIME = report_exporters.PDF_MIME


def report_pdf_bytes(rendered_html):
    """Proxy through the shared exporter module (keeps test patch points stable)."""
    return report_exporters.report_pdf_bytes(rendered_html)


def _resolve_holder(pk: int) -> AssetHolder:
    """Resolve one holder in the active tenant scope, answering 404 otherwise."""
    return get_object_or_404(AssetHolder.objects.for_scope(Scope.current()), pk=pk)


def _submitted_ids(request, *field_names: str) -> list[str]:
    values: list[str] = []
    for name in field_names:
        values.extend(request.POST.getlist(name))
        values.extend(request.POST.getlist(f"{name}[]"))
    return values


def _form_error_message(form) -> str:
    parts: list[str] = []
    for errors in form.errors.values():
        parts.extend(str(error) for error in errors)
    return "; ".join(parts) or str(_("Please correct the form errors."))


def _validation_message(exc: ValidationError) -> str:
    if hasattr(exc, "messages"):
        return "; ".join(str(message) for message in exc.messages)
    return str(exc)


class _OffboardingHolderActionView(LoginRequiredMixin, View):
    """Shared holder resolution, per-object RBAC, and HTMX/redirect response."""

    form_class = None
    success_message = _("Offboarding action completed.")

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.holder = _resolve_holder(kwargs["pk"])
        if not self.has_permission(request):
            raise PermissionDenied
        return View.dispatch(self, request, *args, **kwargs)

    def has_permission(self, request) -> bool:
        return True

    def perform_action(self, request, form):
        raise NotImplementedError

    def _offboarding_url(self) -> str:
        detail_url = reverse("organization:assetholder_detail", kwargs={"pk": self.holder.pk})
        return f"{detail_url}?tab=offboarding"

    def _success(self, request, result):
        message = str((result or {}).get("message") or self.success_message)
        if is_htmx_request(request):
            return success_response(message, trigger="tableRefreshRequired")
        messages.success(request, message)
        return redirect(self._offboarding_url())

    def _failure(self, request, message: str):
        if is_htmx_request(request):
            return error_response(message)
        messages.error(request, message)
        return redirect(self._offboarding_url())

    def post(self, request, *args, **kwargs):
        form = self.form_class(request.POST)
        if not form.is_valid():
            return self._failure(request, _form_error_message(form))
        try:
            result = self.perform_action(request, form)
        except ValidationError as exc:
            return self._failure(request, _validation_message(exc))
        return self._success(request, result)


class OffboardingCheckinAssetsView(_OffboardingHolderActionView):
    """Bulk check-in of selected active asset assignments for one holder."""

    form_class = OffboardingBulkCheckInForm
    success_message = _("Selected assets checked in.")

    def has_permission(self, request) -> bool:
        return request.user.has_perm(CHECKIN_PERMISSION, obj=self.holder)

    def perform_action(self, request, form):
        data = form.cleaned_data
        return bulk_checkin_holder_assets(
            self.holder,
            _submitted_ids(request, "assignment_ids", "asset_assignment_ids"),
            actor=request.user,
            status=data.get("status"),
            location=data.get("location"),
            checkin_date=data.get("checkin_date"),
            notes=data.get("notes") or "",
            request=request,
        )


class OffboardingReclaimSeatsView(_OffboardingHolderActionView):
    """Bulk reclaim of selected license seats and SaaS subscription assignments."""

    form_class = OffboardingReclaimForm
    success_message = _("Selected seats and subscriptions reclaimed.")

    def _submitted_license_ids(self, request):
        return _submitted_ids(request, "license_seat_ids", "license_ids")

    def _submitted_subscription_ids(self, request):
        return _submitted_ids(request, "subscription_assignment_ids", "subscription_ids")

    def has_permission(self, request) -> bool:
        license_ids = [value for value in self._submitted_license_ids(request) if value]
        subscription_ids = [value for value in self._submitted_subscription_ids(request) if value]
        if license_ids and not request.user.has_perm(LICENSE_RECLAIM_PERMISSION, obj=self.holder):
            return False
        if subscription_ids and not request.user.has_perm(SUBSCRIPTION_RECLAIM_PERMISSION, obj=self.holder):
            return False
        return True

    def perform_action(self, request, form):
        return bulk_reclaim_holder_seats(
            self.holder,
            license_seat_ids=self._submitted_license_ids(request),
            subscription_assignment_ids=self._submitted_subscription_ids(request),
            actor=request.user,
            reason=form.cleaned_data.get("reason") or "",
            request=request,
        )


class OffboardingCustodyActionView(_OffboardingHolderActionView):
    """Close or flag selected pending custody receipts for one holder."""

    form_class = OffboardingCustodyActionForm
    success_message = _("Custody receipts updated.")

    def has_permission(self, request) -> bool:
        if not request.user.has_perm(VIEW_CUSTODY_PERMISSION, obj=self.holder):
            return False
        action = request.POST.get("action")
        if action == OffboardingCustodyActionForm.ACTION_CLOSE:
            return request.user.has_perm(CLOSE_CUSTODY_PERMISSION, obj=self.holder)
        if action == OffboardingCustodyActionForm.ACTION_FLAG:
            return request.user.has_perm(FLAG_CUSTODY_PERMISSION, obj=self.holder)
        return True

    def perform_action(self, request, form):
        data = form.cleaned_data
        return bulk_close_or_flag_holder_custody_receipts(
            self.holder,
            _submitted_ids(request, "receipt_ids", "custody_receipt_ids"),
            action=data["action"],
            actor=request.user,
            reason=data.get("reason") or data.get("note") or "",
            request=request,
        )


class _OffboardingExportView(LoginRequiredMixin, View):
    """Shared authorization and export-data composition for PDF/CSV downloads."""

    def get_export(self, request, pk):
        holder = _resolve_holder(pk)
        if not request.user.has_perm(VIEW_HOLDER_PERMISSION, obj=holder):
            raise PermissionDenied
        include_custody = request.user.has_perm(VIEW_CUSTODY_PERMISSION, obj=holder)
        request_id = get_current_request_id()
        data = build_offboarding_export_data(
            holder,
            actor=request.user,
            include_custody=include_custody,
            request_id=str(request_id) if request_id else "",
        )
        return holder, data

    @staticmethod
    def filename(holder, extension: str) -> str:
        return f"offboarding-{holder.pk}-{timezone.now().strftime('%Y%m%d')}.{extension}"


class OffboardingExportPdfView(_OffboardingExportView):
    """Download the offboarding summary as a PDF."""

    def get(self, request, *args, **kwargs):
        holder, data = self.get_export(request, kwargs["pk"])
        rendered_html = render_to_string(
            "organization/assetholders/offboarding_summary_pdf.html",
            {
                "request": request,
                "holder": holder,
                "export_data": data,
                "data": data,
                "header": data.header,
                "obligations": data.obligations,
                "omissions": data.omissions,
                "recent_activity": data.recent_activity,
                "digest": data.digest,
            },
            request=request,
        )
        try:
            pdf_bytes = report_pdf_bytes(rendered_html)
        # broad except: render-degrade: renderer failure returns a generic 500 instead of a traceback
        except Exception as exc:
            logger.error(
                "offboarding_pdf_render_failed holder_id=%s actor_id=%s request_id=%s exception_type=%s",
                holder.pk,
                request.user.pk,
                get_current_request_id(),
                type(exc).__name__,
            )
            return HttpResponseServerError(_("Unable to render the offboarding summary PDF."))
        response = HttpResponse(pdf_bytes, content_type=PDF_MIME)
        filename = self.filename(holder, "pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class OffboardingExportCsvView(_OffboardingExportView):
    """Download the offboarding summary as a formula-safe UTF-8 CSV."""

    def get(self, request, *args, **kwargs):
        holder, data = self.get_export(request, kwargs["pk"])
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        header = data.header

        def row(*values):
            writer.writerow([csv_safe(value) for value in values])

        row("Offboarding Summary")
        row("Tenant", header.get("tenant_name", ""))
        row("Holder", header.get("holder_name", ""))
        row("UPN", header.get("holder_upn", ""))
        row("Email", header.get("holder_email", ""))
        row("Readiness", header.get("readiness", ""))
        row("Generated at", header.get("generated_at", ""))
        row("Generated by", header.get("generated_by_username", ""), header.get("generated_by_name", ""))
        row("Request ID", header.get("request_id", ""))
        row("Content SHA-256", data.digest)
        row("")
        row("Outstanding obligations")
        row("Class", "Label", "Description", "URL", "Flag notes")
        for group in data.obligations:
            for item in group["items"]:
                row(
                    group.get("label", ""),
                    item.get("label", ""),
                    item.get("description", ""),
                    item.get("url", ""),
                    " | ".join(item.get("flag_notes", [])),
                )
        for omission in data.omissions:
            row(omission)
        if not data.obligations and not data.omissions:
            row("No outstanding obligations.")
        row("")
        row("Recent offboarding activity")
        row("Asset", "Asset tag", "Checked in at", "Checked in by", "Notes")
        for activity in data.recent_activity:
            row(
                activity.get("asset", ""),
                activity.get("asset_tag", ""),
                activity.get("checked_in_at", ""),
                activity.get("checked_in_by", ""),
                activity.get("notes", ""),
            )
        if not data.recent_activity:
            row("No recent offboarding activity.")

        response = HttpResponse(output.getvalue().encode("utf-8"), content_type="text/csv; charset=utf-8")
        filename = self.filename(holder, "csv")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
