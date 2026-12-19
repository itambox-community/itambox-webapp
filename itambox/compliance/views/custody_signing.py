import logging
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from itambox.ratelimit import get_client_ip
from organization.services.identity_provisioning import login_may_act_as_holder

from ..models import CustodyReceipt, CustodySigningSession, SignatureProviderConfig
from ..providers import (
    OUTCOME_ACCEPTED,
    OUTCOME_DECLINED,
    CallbackRejected,
    SignatureOutcome,
    SignatureProviderError,
)
from ..registry import signature_providers
from ..services import (
    CustodyDecisionRefused,
    ProviderUnavailable,
    handle_provider_callback,
    provider_settings_for,
    receipt_period_is_active,
    record_custody_decision,
    record_provider_outcome,
    resolve_provider_config,
    start_provider_signature,
    validated_signature_image,
)
from .constants import (
    CUSTODY_LINK_TTL,
    CUSTODY_SIGNING_SESSION_TOKEN_PATTERN,
    CUSTODY_TOKEN_PATTERN,
)

logger = logging.getLogger(__name__)


def _signature_provider_unavailable_response(request):
    return _custody_error_response(
        request,
        error_code="custody_provider_unavailable",
        title="Signature Provider Unavailable",
        error="The signature provider for this custody receipt is not available. Contact your IT administrator.",
        status=503,
    )


def _external_signature_redirect(receipt, request):
    if receipt.signature_provider == "local":
        return None
    provider = signature_providers.get(receipt.signature_provider)
    if provider is None:
        # Fail closed: never fall back to the local pad for a receipt whose
        # template chose a different provider.
        logger.error(
            "Custody receipt_id=%s names unregistered signature provider %r",
            receipt.pk,
            receipt.signature_provider,
        )
        return _signature_provider_unavailable_response(request)
    return_url = reverse("compliance:custody_provider_return", kwargs={"token": receipt.token})
    try:
        result = start_provider_signature(receipt, provider, request=request, return_url=_absolute(request, return_url))
    except ProviderUnavailable:
        logger.error(
            "Custody receipt_id=%s has no active configuration for signature provider %r",
            receipt.pk,
            receipt.signature_provider,
        )
        return _signature_provider_unavailable_response(request)
    except SignatureProviderError as exc:
        logger.error(
            "Custody receipt_id=%s signature provider %r failed to start: %s",
            receipt.pk,
            receipt.signature_provider,
            type(exc).__name__,
        )
        return _signature_provider_failed_response(request)
    if result is None:
        return None
    url = result.redirect_url
    if request.GET.get("onsite") == "true":
        parsed_url = urlparse(url)
        query = dict(parse_qsl(parsed_url.query))
        query["onsite"] = "true"
        url = urlunparse(parsed_url._replace(query=urlencode(query)))
    return redirect(url)


def _absolute(request, path):
    base_url = getattr(settings, "ITAMBOX_BASE_URL", "")
    return f"{base_url}{path}" if base_url else request.build_absolute_uri(path)


def _signature_provider_failed_response(request):
    return _custody_error_response(
        request,
        error_code="custody_provider_failed",
        title="Signature Provider Error",
        error="The signature provider could not start signing. Try again later or contact your IT administrator.",
        status=502,
    )


def _external_provider_response(request, receipt, holder):
    if receipt.signature_provider == "local":
        return None
    if not request.user.is_authenticated:
        return _signer_error_response(request, holder, require_authenticated=True)
    return _external_signature_redirect(receipt, request)


def _custody_error_response(request, *, error_code, title, error, status):
    return render(
        request,
        "compliance/custody/sign_error.html",
        {
            "error_code": error_code,
            "error_title": title,
            "error": error,
        },
        status=status,
    )


def _completed_receipt_response(request, receipt):
    if receipt.acceptance_status == CustodyReceipt.STATUS_ACCEPTED:
        context = {"receipt": receipt, "asset": receipt.asset, "holder": receipt.holder}
        return render(request, "compliance/custody/receipt_success.html", context)
    if receipt.acceptance_status == CustodyReceipt.STATUS_DECLINED:
        return _custody_error_response(
            request,
            error_code="custody_declined",
            title="Custody Transfer Declined",
            error="This custody transfer has been declined.",
            status=200,
        )
    if receipt.acceptance_status == CustodyReceipt.STATUS_SUPERSEDED:
        return _custody_superseded_response(request)
    return None


def _custody_superseded_response(request):
    return _custody_error_response(
        request,
        error_code="custody_superseded",
        title="Custody Receipt Superseded",
        error="This custody receipt is no longer valid because the asset is no longer assigned to you.",
        status=410,
    )


def _receipt_period_is_active(receipt):
    """True while the custody period the receipt evidences is the asset's active one."""
    return receipt_period_is_active(receipt)


def _superseded_pending_response(request, receipt):
    if receipt.acceptance_status == CustodyReceipt.STATUS_PENDING and not _receipt_period_is_active(receipt):
        return _custody_superseded_response(request)
    return None


def _expired_receipt_response(request, receipt, *, signing_session=None):
    if signing_session is not None:
        # A valid signing session is the operator-authorized, fresh handoff
        # channel (30-minute TTL, one-time consumption) and overrides the
        # bearer-link TTL — the link-TTL check applies only to the unassisted
        # path without a session.
        return None
    if receipt.created_date is None or receipt.created_date + CUSTODY_LINK_TTL <= timezone.now():
        return _custody_error_response(
            request,
            error_code="custody_link_expired",
            title="Custody Link Expired",
            error="This custody acceptance link has expired. Request a new link from your IT administrator.",
            status=410,
        )
    return None


def _signer_error_response(request, holder, *, require_authenticated=False):
    if holder is None:
        return _custody_error_response(
            request,
            error_code="wrong_recipient",
            title="Recipient Verification Failed",
            error="You are not the intended recipient of this custody receipt.",
            status=403,
        )
    if not request.user.is_authenticated:
        if require_authenticated:
            return _custody_error_response(
                request,
                error_code="recipient_authentication_required",
                title="Recipient Authentication Required",
                error="Sign in as the intended recipient before completing this custody action.",
                status=403,
            )
        return None
    if not login_may_act_as_holder(request.user, holder):
        return _custody_error_response(
            request,
            error_code="wrong_recipient",
            title="Recipient Verification Failed",
            error="You are not the intended recipient of this custody receipt.",
            status=403,
        )
    return None


def _resolve_custody_receipt(token):
    if CUSTODY_TOKEN_PATTERN.fullmatch(token) is None:
        return None
    return (
        CustodyReceipt.objects.select_related("asset", "asset__tenant", "holder", "holder__user")
        .filter(token=token)
        .first()
    )


def _custody_signing_session_error_response(request, *, gone):
    if gone:
        return _custody_error_response(
            request,
            error_code="custody_session_expired_or_used",
            title="Custody Signing Session Unavailable",
            error="This custody signing session has expired or is no longer available.",
            status=410,
        )
    return _custody_error_response(
        request,
        error_code="custody_session_unavailable",
        title="Custody Signing Session Unavailable",
        error="The requested custody signing session is unavailable.",
        status=404,
    )


def _custody_signing_session_state_error(request, signing_session, receipt):
    if (
        signing_session.receipt_id != receipt.pk
        or signing_session.intended_holder_id is None
        or signing_session.intended_holder_id != receipt.holder_id
    ):
        return _custody_signing_session_error_response(request, gone=False)
    if (
        signing_session.consumed_at is not None
        or signing_session.canceled_at is not None
        or signing_session.expires_at <= timezone.now()
    ):
        return _custody_signing_session_error_response(request, gone=True)
    return None


def _resolve_custody_signing_session(request, receipt):
    session_token = request.GET.get("session")
    if session_token is None:
        return None, None
    if CUSTODY_SIGNING_SESSION_TOKEN_PATTERN.fullmatch(session_token) is None:
        return None, _custody_signing_session_error_response(request, gone=False)
    # unscoped: public signing token resolves the session without a logged-in tenant scope
    signing_session = (
        CustodySigningSession._base_manager.select_related("intended_holder", "intended_holder__user")
        .filter(token=session_token, receipt_id=receipt.pk)
        .first()
    )
    if signing_session is None:
        return None, _custody_signing_session_error_response(request, gone=False)
    state_error = _custody_signing_session_state_error(request, signing_session, receipt)
    return signing_session, state_error


def _resolve_custody_signing_context(request, receipt):
    signing_session, context_error = _resolve_custody_signing_session(request, receipt)
    if context_error is not None:
        return None, None, context_error
    holder = signing_session.intended_holder if signing_session is not None else receipt.holder
    return signing_session, holder, _signer_error_response(request, holder)


def _lock_custody_signing_session(request, receipt, signing_session):
    if signing_session is None:
        return None, None
    # unscoped: public signing session lock by pk; token possession is the authorization
    signing_session = (
        CustodySigningSession._base_manager.select_for_update()
        .filter(pk=signing_session.pk, receipt_id=receipt.pk)
        .first()
    )
    if signing_session is None:
        return None, _custody_signing_session_error_response(request, gone=False)
    return signing_session, _custody_signing_session_state_error(request, signing_session, receipt)


def _process_custody_post(request, token, receipt, signing_session=None):
    with transaction.atomic():
        # Re-fetch under a row lock and re-check status so concurrent or
        # double-submitted POSTs cannot compute non-deterministic evidence.
        receipt = CustodyReceipt.objects.select_for_update().get(pk=receipt.pk)

        signing_session, session_error = _lock_custody_signing_session(request, receipt, signing_session)
        if session_error is not None:
            return session_error

        asset = receipt.asset
        holder = signing_session.intended_holder if signing_session is not None else receipt.holder
        signer_error = _signer_error_response(request, holder, require_authenticated=True)
        if signer_error is not None:
            return signer_error

        completed_response = _completed_receipt_response(request, receipt)
        if completed_response is not None:
            return completed_response

        action = request.POST.get("action", "accept")
        if action == "decline":
            outcome = SignatureOutcome(status=OUTCOME_DECLINED)
        else:
            signature = validated_signature_image(request.POST.get("signature_canvas"))
            if signature is None:
                return render(
                    request,
                    "compliance/custody/sign_portal.html",
                    {
                        "asset": asset,
                        "holder": holder,
                        "token": token,
                        "receipt": receipt,
                        "error": "Please provide a valid signature.",
                    },
                )
            outcome = SignatureOutcome(status=OUTCOME_ACCEPTED, signature_image=signature)

        try:
            record_custody_decision(
                receipt,
                outcome,
                method="digital",
                client_ip=get_client_ip(request),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
                signing_session=signing_session,
                actor_id=request.user.pk,
            )
        except CustodyDecisionRefused as refused:
            if refused.reason == "superseded":
                return _custody_superseded_response(request)
            raise
        return _decision_response(request, receipt, holder)


def _decision_response(request, receipt, holder):
    if receipt.acceptance_status == CustodyReceipt.STATUS_DECLINED:
        return _custody_error_response(
            request,
            error_code="custody_declined",
            title="Custody Transfer Declined",
            error="You have declined the custody transfer.",
            status=200,
        )
    return render(
        request,
        "compliance/custody/receipt_success.html",
        {"receipt": receipt, "asset": receipt.asset, "holder": holder},
    )


def _pre_sign_response(request, receipt, holder):
    if receipt.acceptance_status != CustodyReceipt.STATUS_PENDING:
        if not request.user.is_authenticated:
            return _signer_error_response(request, holder, require_authenticated=True)
        return _completed_receipt_response(request, receipt)
    superseded_response = _superseded_pending_response(request, receipt)
    if superseded_response is not None:
        return superseded_response
    return _external_provider_response(request, receipt, holder)


def custody_eula_sign(request, token):
    receipt = _resolve_custody_receipt(token)
    if receipt is None:
        return _custody_error_response(
            request,
            error_code="custody_link_unavailable",
            title="Custody Link Unavailable",
            error="The requested custody link is unavailable.",
            status=404,
        )

    signing_session, holder, signing_context_error = _resolve_custody_signing_context(request, receipt)
    if signing_context_error is not None:
        return signing_context_error

    expired_response = _expired_receipt_response(request, receipt, signing_session=signing_session)
    if expired_response is not None:
        return expired_response
    asset = receipt.asset

    require_signin = settings.REQUIRE_CUSTODY_SIGNIN
    if require_signin and not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())

    pre_sign_response = _pre_sign_response(request, receipt, holder)
    if pre_sign_response is not None:
        return pre_sign_response

    if request.method == "POST":
        signer_error = _signer_error_response(request, holder, require_authenticated=True)
        if signer_error is not None:
            return signer_error
        return _process_custody_post(request, token, receipt, signing_session=signing_session)

    return render(
        request,
        "compliance/custody/sign_portal.html",
        {"asset": asset, "holder": holder, "token": token, "receipt": receipt},
    )


def _provider_return_outcome(request, receipt):
    """Ask the receipt's provider for the outcome on the browser return: (outcome, error response)."""
    provider = signature_providers.get(receipt.signature_provider)
    if provider is None or receipt.signature_provider == "local":
        return None, _signature_provider_unavailable_response(request)
    try:
        settings_for_receipt = provider_settings_for(resolve_provider_config(receipt, provider), request=request)
        outcome = provider.complete_return(receipt, request=request, settings=settings_for_receipt)
    except ProviderUnavailable:
        return None, _signature_provider_unavailable_response(request)
    except SignatureProviderError as exc:
        logger.error(
            "Custody receipt_id=%s signature provider %r failed on return: %s",
            receipt.pk,
            receipt.signature_provider,
            type(exc).__name__,
        )
        return None, _signature_provider_failed_response(request)
    if outcome is None:
        return None, _custody_error_response(
            request,
            error_code="custody_provider_pending",
            title="Waiting for Confirmation",
            error="Your decision was handed to the signature provider. This page will show the result once the "
            "provider confirms it; you can close it now.",
            status=202,
        )
    return outcome, None


def _refused_decision_response(request, receipt, refused):
    if refused.reason == "superseded":
        return _custody_superseded_response(request)
    receipt.refresh_from_db()
    return _completed_receipt_response(request, receipt) or _signature_provider_failed_response(request)


def custody_provider_return(request, token):
    """The provider sends the holder's browser back here after signing."""
    receipt = _resolve_custody_receipt(token)
    if receipt is None:
        return _custody_error_response(
            request,
            error_code="custody_link_unavailable",
            title="Custody Link Unavailable",
            error="The requested custody link is unavailable.",
            status=404,
        )
    holder = receipt.holder
    signer_error = _signer_error_response(request, holder, require_authenticated=True)
    if signer_error is not None:
        return signer_error
    if receipt.acceptance_status != CustodyReceipt.STATUS_PENDING:
        return _completed_receipt_response(request, receipt)
    outcome, error = _provider_return_outcome(request, receipt)
    if error is not None:
        return error
    try:
        receipt = record_provider_outcome(
            receipt.pk,
            outcome,
            provider_name=receipt.signature_provider,
            client_ip=get_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    except CustodyDecisionRefused as refused:
        return _refused_decision_response(request, receipt, refused)
    return _decision_response(request, receipt, holder)


@csrf_exempt
@require_POST
def signature_provider_callback(request, config_pk):
    """Server-to-server callback; the provider authenticates the request itself."""
    # unscoped: provider callbacks carry no session or tenant; the provider's own request authentication is the authority
    config = SignatureProviderConfig._base_manager.filter(pk=config_pk, is_active=True, deleted_at__isnull=True).first()
    provider = signature_providers.get(config.provider) if config is not None else None
    if provider is None:
        return JsonResponse({"status": "unknown_config"}, status=404)
    try:
        event = provider.parse_callback(request, settings=provider_settings_for(config, request=request))
    except CallbackRejected:
        logger.warning("Rejected signature provider callback for config_id=%s", config.pk)
        return JsonResponse({"status": "rejected"}, status=403)
    except SignatureProviderError as exc:
        logger.error("Signature provider callback failed for config_id=%s: %s", config.pk, type(exc).__name__)
        return JsonResponse({"status": "error"}, status=400)
    status = handle_provider_callback(config, event)
    http_status = 404 if status == "unknown_reference" else 200
    return JsonResponse({"status": status}, status=http_status)
