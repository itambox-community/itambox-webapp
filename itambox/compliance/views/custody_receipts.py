import json
import logging

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseServerError
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.generic import View

from core.context import get_current_request_id
from core.reports.exporters import PDF_MIME, report_pdf_bytes
from itambox.views.generic import ObjectDetailView, ObjectListView
from itambox.views.generic.htmx_responses import error_response, is_htmx_request, success_response
from itambox.views.generic.service_views import SimplePostView

from ..filters import CustodyReceiptFilterSet
from ..forms_filter import CustodyReceiptFilterForm
from ..models import CustodyReceipt, CustodySigningSession
from ..services import (
    CustodyHandoffGone,
    CustodyHandoffNotFound,
    CustodyHandoffPermissionDenied,
    build_custody_handoff_url,
    custody_handoff_email_is_configured,
    custody_handoff_qr_module_count,
    custody_handoff_qr_rendered_size,
    render_custody_handoff_qr_svg,
    resolve_custody_handoff,
    scope_custody_receipts,
    send_custody_handoff_email,
    validated_signature_image,
    verify_custody_evidence,
)
from ..tables import CustodyReceiptTable
from .constants import (
    EXPORT_CUSTODY_RECEIPT_PERMISSION,
    PREPARE_CUSTODY_RECEIPT_PERMISSION,
    VIEW_CUSTODY_RECEIPT_PERMISSION,
)

logger = logging.getLogger(__name__)


def _isoformat_or_none(value):
    return value.isoformat() if value is not None else None


def _evidence_export(receipt):
    check = verify_custody_evidence(receipt)
    return {
        "version": receipt.evidence_version,
        "key_id": receipt.evidence_key_id,
        "status": check.status,
        "differing_fields": list(check.differing_fields),
        "snapshot": receipt.evidence_snapshot,
    }


def _custody_receipt_export_payload(receipt):
    # unscoped-objects: caller passes a receipt from a scoped queryset; sessions are bound to its asset tenant
    signing_sessions = (
        CustodySigningSession.objects.select_related("operator", "intended_holder")
        .filter(receipt=receipt, receipt__asset__tenant_id=receipt.asset.tenant_id)
        .order_by("created_at", "pk")
    )
    return {
        "format": "itambox.custody-receipt",
        "version": 1,
        "omitted_sensitive_fields": ["signature_canvas", "signature_data", "token"],
        "receipt": {
            "id": receipt.pk,
            "asset_id": receipt.asset_id,
            "holder_id": receipt.holder_id,
            "custody_template_id": receipt.custody_template_id,
            "signature_provider": receipt.signature_provider,
            "eula_text": receipt.eula_text,
            "disclaimer": receipt.disclaimer,
            "qms_reference": receipt.qms_reference,
            "accepted": receipt.accepted,
            "accepted_date": _isoformat_or_none(receipt.accepted_date),
            "acceptance_method": receipt.acceptance_method,
            "acceptance_status": receipt.acceptance_status,
            "signature_hash": receipt.signature_hash,
            "verification_hash": receipt.verification_hash,
            "signed_at": _isoformat_or_none(receipt.signed_at),
            "eula_version": receipt.eula_version,
            "created_date": _isoformat_or_none(receipt.created_date),
            "ip_address": receipt.ip_address,
            "user_agent": receipt.user_agent,
            "created_at": _isoformat_or_none(receipt.created_at),
            "updated_at": _isoformat_or_none(receipt.updated_at),
        },
        "asset": {
            "id": receipt.asset_id,
            "tenant_id": receipt.asset.tenant_id,
            "name": receipt.asset.name,
            "asset_tag": receipt.asset.asset_tag,
            "serial_number": receipt.asset.serial_number,
        },
        "holder": {
            "id": receipt.holder_id,
            "user_id": receipt.holder.user_id,
            "first_name": receipt.holder.first_name,
            "last_name": receipt.holder.last_name,
            "upn": receipt.holder.upn,
            "email": receipt.holder.email,
        },
        "evidence": _evidence_export(receipt),
        "signing_sessions": [
            {
                "id": signing_session.pk,
                "operator_id": signing_session.operator_id,
                "operator_username": signing_session.operator.get_username(),
                "intended_holder_id": signing_session.intended_holder_id,
                "created_at": _isoformat_or_none(signing_session.created_at),
                "expires_at": _isoformat_or_none(signing_session.expires_at),
                "consumed_at": _isoformat_or_none(signing_session.consumed_at),
                "canceled_at": _isoformat_or_none(signing_session.canceled_at),
                "outcome": signing_session.outcome,
            }
            for signing_session in signing_sessions
        ],
    }


class InternalCustodyPermissionMixin:
    """Render a custody-specific 403 for authenticated internal users."""

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        return render(
            self.request,
            "compliance/custody/internal_permission_error.html",
            {"error_code": "internal_custody_permission_required"},
            status=403,
        )


class CustodyReceiptListView(InternalCustodyPermissionMixin, ObjectListView):
    queryset = CustodyReceipt.objects.select_related("asset", "holder", "custody_template")
    filterset = CustodyReceiptFilterSet
    filterset_form = CustodyReceiptFilterForm
    table = CustodyReceiptTable
    action_buttons = ()

    def get_queryset(self):
        return scope_custody_receipts(
            super().get_queryset(),
            user=self.request.user,
            permission=VIEW_CUSTODY_RECEIPT_PERMISSION,
        )


class CustodyReceiptDetailView(InternalCustodyPermissionMixin, ObjectDetailView):
    queryset = CustodyReceipt.objects.select_related("asset", "asset__tenant", "holder", "custody_template")
    template_name = "compliance/custodyreceipts/custodyreceipt_detail.html"

    def get_queryset(self):
        return scope_custody_receipts(super().get_queryset(), user=self.request.user)

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False
        receipt = self.get_object()
        return self.request.user.has_perm(VIEW_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        receipt = self.object
        signature_image = validated_signature_image(receipt.signature_canvas)
        if signature_image is not None:
            context["signature_image"] = signature_image
        context["evidence_check"] = verify_custody_evidence(receipt)

        now = timezone.now()
        # unscoped-objects: receipt came from the scoped detail queryset; sessions are bound to its asset tenant
        signing_sessions = CustodySigningSession.objects.select_related("operator", "intended_holder").filter(
            receipt=receipt,
            receipt__asset__tenant_id=receipt.asset.tenant_id,
        )
        context["signing_sessions"] = signing_sessions.defer("token")
        context["can_prepare_signing_session"] = (
            receipt.acceptance_status == CustodyReceipt.STATUS_PENDING
            and receipt.holder_id is not None
            and self.request.user.has_perm(PREPARE_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)
        )
        context["can_export_custody_receipt"] = (
            receipt.acceptance_status == CustodyReceipt.STATUS_ACCEPTED
            and receipt.accepted
            and self.request.user.has_perm(EXPORT_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)
        )
        if context["can_prepare_signing_session"]:
            handoff_session = signing_sessions.filter(
                operator=self.request.user,
                intended_holder_id=receipt.holder_id,
                consumed_at__isnull=True,
                canceled_at__isnull=True,
                expires_at__gt=now,
            ).first()
            if handoff_session is not None:
                context["custody_handoff_url"] = build_custody_handoff_url(self.request, receipt, handoff_session)
                context["custody_handoff_expires_at"] = handoff_session.expires_at
                context["custody_handoff_session"] = handoff_session
                context["custody_handoff_qr_url"] = reverse(
                    "compliance:custodyreceipt_handoff_qr",
                    kwargs={"pk": receipt.pk, "session_pk": handoff_session.pk},
                )
                context["custody_handoff_email_url"] = reverse(
                    "compliance:custodyreceipt_handoff_email",
                    kwargs={"pk": receipt.pk, "session_pk": handoff_session.pk},
                )
                context["custody_handoff_qr_module_count"] = custody_handoff_qr_module_count(
                    context["custody_handoff_url"]
                )
                context["custody_handoff_qr_rendered_size"] = custody_handoff_qr_rendered_size(
                    context["custody_handoff_url"]
                )
                context["custody_handoff_email_enabled"] = bool(
                    receipt.holder.email and custody_handoff_email_is_configured()
                )
                context["custody_handoff_email_disabled_reason"] = (
                    _("The holder has no e-mail address.")
                    if not receipt.holder.email
                    else _("E-mail is not configured.")
                )
        return context


class CustodyReceiptPrepareView(InternalCustodyPermissionMixin, SimplePostView):
    queryset = CustodyReceipt.objects.select_related("asset", "asset__tenant", "holder")
    permission_required = PREPARE_CUSTODY_RECEIPT_PERMISSION

    def get_queryset(self):
        return scope_custody_receipts(super().get_queryset(), user=self.request.user)

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False
        receipt = self.get_object()
        return self.request.user.has_perm(PREPARE_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)

    def perform_action(self, receipt, request):
        if receipt.acceptance_status != CustodyReceipt.STATUS_PENDING:
            raise ValidationError("Only pending custody receipts can have a signing session prepared.")
        if receipt.holder_id is None:
            raise ValidationError("A custody signing session requires an intended holder.")
        CustodySigningSession.objects.create(
            receipt=receipt,
            operator=request.user,
            intended_holder=receipt.holder,
        )
        return {"message": "Custody signing session prepared for recipient handoff."}


class CustodyReceiptExportView(InternalCustodyPermissionMixin, ObjectDetailView):
    queryset = CustodyReceipt.objects.select_related("asset", "asset__tenant", "holder")
    permission_required = EXPORT_CUSTODY_RECEIPT_PERMISSION

    def get_queryset(self):
        return scope_custody_receipts(super().get_queryset(), user=self.request.user)

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False
        receipt = self.get_object()
        return self.request.user.has_perm(EXPORT_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)

    def get(self, request, *args, **kwargs):
        receipt = self.get_object()
        if receipt.acceptance_status != CustodyReceipt.STATUS_ACCEPTED or not receipt.accepted:
            raise Http404
        payload = _custody_receipt_export_payload(receipt)
        content = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
        response = HttpResponse(content, content_type="application/json; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="custody-receipt-{receipt.pk}.json"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


def _custody_receipt_pdf_context(receipt):
    payload = _custody_receipt_export_payload(receipt)
    tenant = receipt.asset.tenant
    return {
        "receipt_data": payload["receipt"],
        "asset_data": payload["asset"],
        "holder_data": payload["holder"],
        "signing_sessions": payload["signing_sessions"],
        "tenant_name": tenant.name if tenant is not None else _("Global"),
        "signature_image": validated_signature_image(receipt.signature_canvas),
        "evidence_label": verify_custody_evidence(receipt).label,
    }


class CustodyReceiptPdfExportView(InternalCustodyPermissionMixin, ObjectDetailView):
    queryset = CustodyReceipt.objects.select_related("asset", "asset__tenant", "holder")
    permission_required = EXPORT_CUSTODY_RECEIPT_PERMISSION

    def get_queryset(self):
        return scope_custody_receipts(super().get_queryset(), user=self.request.user)

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False
        receipt = self.get_object()
        return self.request.user.has_perm(EXPORT_CUSTODY_RECEIPT_PERMISSION, obj=receipt.asset)

    def get(self, request, *args, **kwargs):
        receipt = self.get_object()
        if receipt.acceptance_status != CustodyReceipt.STATUS_ACCEPTED or not receipt.accepted:
            raise Http404
        rendered_html = render_to_string(
            "compliance/custodyreceipts/custodyreceipt_export_pdf.html",
            {"request": request, **_custody_receipt_pdf_context(receipt)},
            request=request,
        )
        try:
            pdf_bytes = report_pdf_bytes(rendered_html)
        # broad except: render-degrade: a renderer failure degrades the export to an error page instead of a crash
        except Exception as exc:
            logger.error(
                "custody_receipt_pdf_render_failed receipt_id=%s tenant_id=%s actor_id=%s request_id=%s "
                "exception_type=%s",
                receipt.pk,
                receipt.asset.tenant_id,
                request.user.pk,
                get_current_request_id(),
                type(exc).__name__,
            )
            return HttpResponseServerError(_("Unable to render the custody receipt PDF."))
        response = HttpResponse(pdf_bytes, content_type=PDF_MIME)
        response["Content-Disposition"] = f'attachment; filename="custody-receipt-{receipt.pk}.pdf"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


def _custody_internal_handoff_gone_response(request):
    return render(
        request,
        "compliance/custody/internal_handoff_error.html",
        {"error_code": "internal_custody_handoff_unavailable"},
        status=410,
    )


def _custody_handoff_outcome_message(outcome):
    result = outcome["result"]
    if result.disposition == "success":
        return _(
            "The handoff e-mail was accepted for delivery. The signing session expires in %(minutes)s minutes."
        ) % {"minutes": outcome["remaining_minutes"]}
    if result.disposition == "retryable":
        return _("Delivery could not be confirmed; the session remains active.")
    raise ValidationError(result.user_message or _("Email delivery was rejected."))


class CustodyHandoffViewBase(InternalCustodyPermissionMixin, LoginRequiredMixin, View):
    def resolve_handoff(self, request, kwargs):
        try:
            return resolve_custody_handoff(
                request,
                receipt_id=kwargs["pk"],
                session_id=kwargs["session_pk"],
            )
        except CustodyHandoffPermissionDenied:
            return self.handle_no_permission()
        except CustodyHandoffNotFound:
            raise Http404 from None
        except CustodyHandoffGone:
            return _custody_internal_handoff_gone_response(request)


class CustodyReceiptHandoffQrView(CustodyHandoffViewBase):
    def get(self, request, *args, **kwargs):
        handoff = self.resolve_handoff(request, kwargs)
        if isinstance(handoff, HttpResponse):
            return handoff
        receipt, signing_session = handoff
        handoff_url = build_custody_handoff_url(request, receipt, signing_session)
        response = HttpResponse(render_custody_handoff_qr_svg(handoff_url), content_type="image/svg+xml")
        response["Content-Disposition"] = f'inline; filename="custody-handoff-{signing_session.pk}.svg"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'"
        response._csp_default_none = True
        return response


class CustodyReceiptHandoffEmailView(CustodyHandoffViewBase):
    def post(self, request, *args, **kwargs):
        handoff = self.resolve_handoff(request, kwargs)
        if isinstance(handoff, HttpResponse):
            return handoff
        receipt, signing_session = handoff
        try:
            outcome = send_custody_handoff_email(request, receipt, signing_session)
            result = outcome["result"]
            message = _custody_handoff_outcome_message(outcome)
        except CustodyHandoffNotFound:
            raise Http404 from None
        except CustodyHandoffGone:
            return _custody_internal_handoff_gone_response(request)
        except ValidationError as exc:
            message = "; ".join(exc.messages)
            if is_htmx_request(request):
                return error_response(message)
            messages.error(request, message)
            return redirect(receipt.get_absolute_url())

        if is_htmx_request(request):
            return success_response(message)
        if result.disposition == "retryable":
            messages.info(request, message)
        else:
            messages.success(request, message)
        return redirect(receipt.get_absolute_url())
