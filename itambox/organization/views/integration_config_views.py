"""Admin Config UI views for per-tenant integration configuration (#1258 WP3).

All views are keyed by ``(tenant, config_type)`` rather than by row primary
key because environment-pinned entries have no database row. Authorization is
anchored to the exact target tenant (``has_perm(..., obj=tenant)``) so a
tenant-group permission on a sibling tenant can never modify another tenant's
authentication configuration. Environment-pinned entries are read-only in the
UI and every mutation against them is refused server-side with ``409 Conflict``.
"""

import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django_q.tasks import async_task

from assets.tasks.intune_sync import (
    INTUNE_JOB_NAME_PREFIX,
    intune_schedule_row,
    intune_sync_run_guard,
    reconcile_intune_schedule,
    remove_intune_schedule_for_tenant,
)
from core import config_store
from core.choices import IntegrationConfigType
from core.config_diagnostics import DiagnosticCheck, DiagnosticResult, record_test_result, run_diagnostics
from core.crypto import is_using_derived_encryption_key
from core.managers import Scope
from core.models import Job, TenantIntegrationConfig
from itambox.ratelimit import is_rate_limited
from organization.forms.integration_config_forms import FORM_BY_CONFIG_TYPE, LoginDiscoveryConfigForm, _is_empty
from organization.models import Tenant

#: Display order of the per-tenant connector types on overview and tab pages.
PER_TENANT_CONFIG_TYPES = (
    config_store.CONFIG_OIDC,
    config_store.CONFIG_SAML,
    config_store.CONFIG_LDAP,
    config_store.CONFIG_INTUNE,
    config_store.CONFIG_LOGIN_DISCOVERY,
)

CONFIG_TYPE_LABELS = {value: label for value, label, _color in IntegrationConfigType.CHOICES}

#: Bound for the connection-test endpoint: outbound probes are expensive, so
#: each client IP gets a small per-target budget per window.
TEST_RATE_LIMIT = 10
TEST_RATE_PERIOD = 60

VIEW_PERMISSION = "core.view_tenantintegrationconfig"
CHANGE_PERMISSION = "core.change_tenantintegrationconfig"
DELETE_PERMISSION = "core.delete_tenantintegrationconfig"


def build_status(tenant, config_type, entry, row):
    """One connector status dict for overview cells, tab cards and detail pages.

    ``entry`` is the :class:`core.config_store.ResolvedConfig` for the pair
    (``None`` when unconfigured) and ``row`` the database row if one exists
    (including disabled rows, which ``resolve`` never returns). The environment
    wins whole-entry: an env-pinned pair reports ``env`` even when a shadowed
    database row exists.
    """
    state = "unconfigured"
    env_setting = None
    if entry is not None and entry.source == config_store.SOURCE_ENV:
        state = "env"
        env_setting = entry.env_setting
    elif row is not None and not row.enabled:
        state = "disabled"
    elif row is not None or (entry is not None and entry.source == config_store.SOURCE_DB):
        state = "ui"
    return {
        "tenant": tenant,
        "config_type": config_type,
        "label": CONFIG_TYPE_LABELS.get(config_type, config_type),
        "state": state,
        "env_setting": env_setting,
        "shadowed": state == "env" and row is not None,
        "read_only": state == "env",
        "row_pk": row.pk if row is not None else None,
        "last_test_status": row.last_test_status if row is not None else None,
        "last_tested_at": row.last_tested_at if row is not None else None,
        "last_test_message": row.last_test_message if row is not None else "",
        "secrets_version": row.secrets_version if row is not None else 0,
    }


def _format_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, indent=2, sort_keys=True)
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    return str(value)


def _scoped_rows(tenant=None, tenants=None):
    """Integration config rows narrowed to the explicit scope (gate-clean read)."""
    queryset = TenantIntegrationConfig.objects.for_scope(Scope.current())
    if tenant is not None:
        return queryset.filter(tenant=tenant, config_type__in=PER_TENANT_CONFIG_TYPES)
    return queryset.filter(tenant__in=tenants, config_type__in=PER_TENANT_CONFIG_TYPES)


class IntegrationOverviewView(LoginRequiredMixin, View):
    """Tenant-scoped overview of every connector status ("Tenant Integrations & SSO")."""

    def get(self, request):
        tenants = list(
            Tenant.objects.for_scope(
                Scope.current(),
                required_permission=VIEW_PERMISSION,
                permission_mode="any",
            ).order_by("name")
        )
        entries = {config_type: config_store.configured_entries(config_type) for config_type in PER_TENANT_CONFIG_TYPES}
        row_map = {(row.tenant_id, row.config_type): row for row in _scoped_rows(tenants=tenants)}
        table_rows = [
            {
                "tenant": tenant,
                "cells": [
                    build_status(
                        tenant,
                        config_type,
                        entries[config_type].get(tenant.slug),
                        row_map.get((tenant.pk, config_type)),
                    )
                    for config_type in PER_TENANT_CONFIG_TYPES
                ],
            }
            for tenant in tenants
        ]
        return render(
            request,
            "organization/integrations/overview.html",
            {
                "table_rows": table_rows,
                "config_columns": [
                    {"type": config_type, "label": CONFIG_TYPE_LABELS.get(config_type, config_type)}
                    for config_type in PER_TENANT_CONFIG_TYPES
                ],
                "encryption_warning": self._encryption_warning(request),
            },
        )

    @staticmethod
    def _encryption_warning(request):
        """The derived-key banner only for users who can actually manage configs."""
        if not (request.user.is_superuser or request.user.has_perm(VIEW_PERMISSION)):
            return False
        return is_using_derived_encryption_key()


class TenantIntegrationsTabView(LoginRequiredMixin, View):
    """Lazy ``hx-get`` partial for the "Integrations & SSO" tab on the tenant detail page."""

    def get(self, request, pk):
        tenant = get_object_or_404(Tenant.objects.for_scope(Scope.current()), pk=pk)
        if not (request.user.is_superuser or request.user.has_perm(VIEW_PERMISSION, obj=tenant)):
            raise PermissionDenied(_("You do not have permission to view this tenant's integrations."))
        entries = {config_type: config_store.configured_entries(config_type) for config_type in PER_TENANT_CONFIG_TYPES}
        row_map = {row.config_type: row for row in _scoped_rows(tenant=tenant)}
        cards = [
            build_status(tenant, config_type, entries[config_type].get(tenant.slug), row_map.get(config_type))
            for config_type in PER_TENANT_CONFIG_TYPES
        ]
        return render(
            request,
            "organization/tenants/_tab_integrations.html",
            {
                "tenant": tenant,
                "cards": cards,
                "encryption_warning": is_using_derived_encryption_key(),
            },
        )


class TenantIntegrationBaseView(LoginRequiredMixin, View):
    """Resolves the (tenant, config_type) target and anchors authorization to it."""

    @cached_property
    def tenant(self):
        return get_object_or_404(Tenant.objects.for_scope(Scope.current()), pk=self.kwargs["pk"])

    @cached_property
    def config_type(self):
        config_type = self.kwargs["config_type"]
        if config_type not in PER_TENANT_CONFIG_TYPES:
            raise Http404(_("Unknown integration configuration type."))
        return config_type

    @cached_property
    def resolved(self):
        return config_store.resolve(self.tenant.slug, self.config_type)

    @cached_property
    def row(self):
        return _scoped_rows(tenant=self.tenant).filter(config_type=self.config_type).first()

    @cached_property
    def status(self):
        entry = self.resolved if self.resolved.configured else None
        return build_status(self.tenant, self.config_type, entry, self.row)

    def requires_superuser(self):
        """Superuser-managed config types: login discovery and LDAP (#1319).

        Login-discovery claims are superuser-managed per the design's claim
        policy. The LDAP connector is superuser-managed as well: the saved
        ``SERVER_URI`` names the host and port that every outbound LDAP
        connection targets, so a tenant admin holding the change permission
        could store an arbitrary internal address and trigger the connection
        through the LDAP sync job (classified errors surface in job logs and
        notifications) or through login attempts against
        ``MultiTenantLDAPBackend`` — a blind port-scan oracle (#1319). The
        bind probe opens the same raw TCP connection, so gating only the test
        action would leave the edit path as the oracle. The HTTP probes are
        already pinned and address-validated by ``core.http.request_pinned``;
        python-ldap offers no equivalent seam, and blocking private address
        ranges would break internal directory servers, so the whole connector
        is gated on the platform superuser instead of on the target address.
        Tenant admins keep read access and can still run ``tenant_ldap_sync``
        against the operator-configured directory.
        """
        return self.config_type in (config_store.CONFIG_LOGIN_DISCOVERY, config_store.CONFIG_LDAP)

    def can_view(self):
        return self.request.user.is_superuser or self.request.user.has_perm(VIEW_PERMISSION, obj=self.tenant)

    def can_change(self):
        if self.requires_superuser():
            return self.request.user.is_superuser
        return self.request.user.is_superuser or self.request.user.has_perm(CHANGE_PERMISSION, obj=self.tenant)

    def can_delete(self):
        if self.requires_superuser():
            return self.request.user.is_superuser
        return self.request.user.is_superuser or self.request.user.has_perm(DELETE_PERMISSION, obj=self.tenant)

    def can_test(self):
        """Testing requires the same role as changing; superuser-managed types stay superuser-only."""
        return self.can_change()

    def check_view_permission(self):
        if not self.can_view():
            raise PermissionDenied(_("You do not have permission to view this integration configuration."))

    def detail_url(self):
        return reverse(
            "organization:tenant_integration_config_detail",
            kwargs={"pk": self.tenant.pk, "config_type": self.config_type},
        )

    def display_settings(self):
        """Non-secret settings items plus the names of configured secret keys.

        Secret values are never passed to the template: only their key names,
        rendered masked. The split mirrors ``config_store.split_secrets``.
        """
        data = self.resolved.data if isinstance(self.resolved.data, dict) else {}
        secret_keys = config_store.SECRET_KEYS_BY_CONFIG_TYPE.get(self.config_type, frozenset())
        items, secrets = [], []
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            if key.upper() in secret_keys:
                secrets.append(key)
            else:
                items.append((key, _format_value(value)))
        return sorted(items), sorted(secrets)

    def detail_context(self, *, error=None, notice=None):
        items, secrets = self.display_settings()
        context = {
            "tenant": self.tenant,
            "config_type": self.config_type,
            "config_label": CONFIG_TYPE_LABELS.get(self.config_type, self.config_type),
            "status": self.status,
            "resolved": self.resolved,
            "row": self.row,
            "settings_items": items,
            "secret_keys": secrets,
            "error": error,
            "notice": notice,
            "can_change": self.can_change(),
            "can_test": self.can_test(),
            "can_delete": self.can_delete(),
            "encryption_warning": is_using_derived_encryption_key(),
        }
        if self.config_type == config_store.CONFIG_INTUNE:
            context.update(
                {
                    "intune_schedule": intune_schedule_row(self.tenant.pk),
                    "intune_sync_configured": self.resolved.configured and self.resolved.enabled,
                }
            )
        return context

    def env_conflict_response(self, request):
        """``409 Conflict`` for any mutation against an environment-pinned entry."""
        setting = self.resolved.env_setting or _("the environment")
        message = _(
            "This configuration is managed by the environment (%(setting)s) and is read-only. "
            "Remove the environment entry to manage it here."
        ) % {"setting": setting}
        return render(request, "organization/integrations/detail.html", self.detail_context(error=message), status=409)


class TenantIntegrationConfigDetailView(TenantIntegrationBaseView):
    """Read-only status card for one (tenant, config_type) pair."""

    def get(self, request, *args, **kwargs):
        self.check_view_permission()
        notice = None
        if self.resolved.read_only:
            notice = _("Managed by environment: %(setting)s. This entry is read-only.") % {
                "setting": self.resolved.env_setting or _("the environment")
            }
        return render(request, "organization/integrations/detail.html", self.detail_context(notice=notice))


class TenantIntegrationConfigEditView(TenantIntegrationBaseView):
    """Create/update form; environment-pinned entries render read-only and refuse POSTs."""

    def get(self, request, *args, **kwargs):
        self.check_view_permission()
        if self.resolved.read_only:
            return render(request, "organization/integrations/detail.html", self.detail_context())
        if not self.can_change():
            raise PermissionDenied(_("You do not have permission to edit this integration configuration."))
        return render(request, "organization/integrations/form.html", self.form_context(self.build_form()))

    def post(self, request, *args, **kwargs):
        if not self.can_change():
            raise PermissionDenied(_("You do not have permission to edit this integration configuration."))
        if self.resolved.read_only:
            return self.env_conflict_response(request)
        form = self.build_form(data=request.POST)
        if not form.is_valid():
            return render(request, "organization/integrations/form.html", self.form_context(form))
        row = self.row or TenantIntegrationConfig(tenant=self.tenant, config_type=self.config_type)
        form.apply_to_row(row)
        if error_response := self._validate_and_save(request, form, row):
            return error_response
        messages.success(request, _("Integration configuration saved."))
        return redirect(self.detail_url())

    def build_form(self, data=None):
        return FORM_BY_CONFIG_TYPE[self.config_type](
            data=data,
            tenant=self.tenant,
            row=self.row,
            user=self.request.user,
            cancel_url=self.detail_url(),
        )

    def form_context(self, form):
        context = self.detail_context()
        context.update(
            {
                "form": form,
                "test_url": reverse(
                    "organization:tenant_integration_config_test",
                    kwargs={"pk": self.tenant.pk, "config_type": self.config_type},
                ),
                "is_new": self.row is None,
            }
        )
        return context

    def _validate_and_save(self, request, form, row):
        """Full model validation, save and login-domain sync; returns an error response or None.

        The save and the domain sync run in a single transaction: a failure
        during the sync (model validation or a claim race on the unique
        domain constraint) rolls the config row back instead of leaving a
        half-written state behind, and surfaces as a form error rather than
        a 500.
        """
        try:
            row.full_clean()
        except ValidationError as exc:
            # Model validation errors carry an error dict keyed by model field
            # names; flatten them onto the form's non-field errors.
            form.add_error(None, exc.messages)
            return render(request, "organization/integrations/form.html", self.form_context(form))
        try:
            with transaction.atomic():
                row.save()
                if isinstance(form, LoginDiscoveryConfigForm):
                    form.sync_login_domains(row)
                if self.config_type == config_store.CONFIG_INTUNE:
                    # Defer the schedule registration to the commit so a
                    # rolled-back save never leaves a schedule pointing at a
                    # configuration that does not exist.
                    tenant = self.tenant
                    transaction.on_commit(lambda: reconcile_intune_schedule(tenant, row))
        except ValidationError as exc:
            # Only the login-domain sync raises here, after the save; the
            # atomic block has already rolled the row save back.
            field = "domains" if isinstance(form, LoginDiscoveryConfigForm) else None
            form.add_error(field, exc.messages)
            return render(request, "organization/integrations/form.html", self.form_context(form))
        except IntegrityError:
            # A concurrent write won the uniqueness race after the form's
            # pre-checks (e.g. another session claimed the same domain).
            if isinstance(form, LoginDiscoveryConfigForm):
                form.add_error(
                    "domains",
                    _("A domain was claimed concurrently; please review the domains and save again."),
                )
            else:
                form.add_error(
                    None,
                    _("This configuration changed concurrently; please review your input and save again."),
                )
            return render(request, "organization/integrations/form.html", self.form_context(form))
        return None


class TenantIntegrationConfigDeleteView(TenantIntegrationBaseView):
    """Soft-delete a UI-managed configuration; environment-pinned entries refuse with 409."""

    def get(self, request, *args, **kwargs):
        self.check_view_permission()
        if not self.can_delete():
            raise PermissionDenied(_("You do not have permission to delete this integration configuration."))
        if self.resolved.read_only:
            return render(request, "organization/integrations/detail.html", self.detail_context())
        if self.row is None:
            raise Http404(_("No database configuration exists for this entry."))
        return render(request, "organization/integrations/confirm_delete.html", self.detail_context())

    def post(self, request, *args, **kwargs):
        if not self.can_delete():
            raise PermissionDenied(_("You do not have permission to delete this integration configuration."))
        if self.resolved.read_only:
            return self.env_conflict_response(request)
        if self.row is None:
            raise Http404(_("No database configuration exists for this entry."))
        row = self.row
        with transaction.atomic():
            for claim in row.login_domains.all():
                claim.delete()
            row.delete()
            if self.config_type == config_store.CONFIG_INTUNE:
                tenant_pk = self.tenant.pk
                transaction.on_commit(lambda: remove_intune_schedule_for_tenant(tenant_pk))
        messages.success(request, _("Integration configuration deleted."))
        return redirect("organization:integration_overview")


class TenantIntegrationConfigTestView(TenantIntegrationBaseView):
    """POST-only HTMX "Test Connection" action backed by the WP2 dry-run diagnostics.

    The submitted form payload (including unsaved edits) is validated in
    memory; the stored secret is resolved in memory by the diagnostics module
    when a secret input is blank. The result is persisted via
    ``record_test_result`` only when an unmodified saved database config was
    tested — draft payloads and environment entries never write anything.

    Connectors whose probe opens a raw socket to an operator-supplied target
    (LDAP) are superuser-managed entirely via :meth:`requires_superuser`
    (#1319); the button is hidden for everyone else.
    """

    def post(self, request, *args, **kwargs):
        self.check_view_permission()
        if not self.can_test():
            raise PermissionDenied(_("You do not have permission to test this integration configuration."))
        if is_rate_limited(
            request,
            key_suffix=f"integration_test_{self.tenant.pk}_{self.config_type}",
            limit=TEST_RATE_LIMIT,
            period=TEST_RATE_PERIOD,
        ):
            return HttpResponse(
                _("Too many requests. Please try again in a minute."),
                status=429,
                content_type="text/plain",
            )
        payload, draft, payload_error = self.test_payload(request)
        if payload_error is not None:
            result = payload_error
        else:
            result = run_diagnostics(
                self.config_type,
                payload,
                tenant_slug=self.tenant.slug,
                tenant_id=self.tenant.pk,
                actor_id=request.user.pk,
            )
        recorded = False
        if payload_error is None and self.row is not None and not self.resolved.read_only and not draft:
            record_test_result(self.row, result)
            recorded = True
        return render(
            request,
            "integrations/_test_results.html",
            {
                "result": result,
                "recorded": recorded,
                "config_label": CONFIG_TYPE_LABELS.get(self.config_type, self.config_type),
                "tenant": self.tenant,
            },
        )

    def test_payload(self, request):
        """Build the payload under test; returns ``(payload, draft, error_result)``.

        When the POST carries form fields (the edit form's test button), the
        form payload is validated in memory. Otherwise the stored/resolved
        configuration is tested as-is. ``draft`` marks payloads that differ
        from the saved row and must never be persisted as a test result.
        """
        form_class = FORM_BY_CONFIG_TYPE[self.config_type]
        field_names = set(form_class.base_fields) | {"enabled"}
        if not any(name in request.POST for name in field_names):
            return self.stored_payload(), False, None
        form = form_class(data=request.POST, tenant=self.tenant, row=self.row, user=request.user)
        if not form.is_valid():
            return None, True, self.invalid_payload_result()
        payload = form.build_payload()
        return payload, self.is_draft(form, payload), None

    def stored_payload(self):
        """The saved configuration as payload; secrets are merged in memory by the diagnostics."""
        if self.row is not None and not self.resolved.read_only:
            return dict(self.row.settings_data) if isinstance(self.row.settings_data, dict) else {}
        data = self.resolved.data if isinstance(self.resolved.data, dict) else {}
        settings_data, _secrets = config_store.split_secrets(self.config_type, data)
        return settings_data

    def is_draft(self, form, payload):
        """Whether the tested payload differs from the saved row (never recorded)."""
        if self.row is None:
            return True
        for name in form.secret_fields:
            if not _is_empty(form.cleaned_data.get(name)):
                return True
        settings_data, _secrets = config_store.split_secrets(self.config_type, payload)
        stored = self.row.settings_data if isinstance(self.row.settings_data, dict) else {}
        return settings_data != stored

    @staticmethod
    def invalid_payload_result():
        """A secret-free failed result for form-invalid test submissions."""
        return DiagnosticResult(
            "payload",
            (
                DiagnosticCheck(
                    "payload",
                    "failed",
                    str(_("The submitted configuration is invalid; fix the form errors before testing.")),
                ),
            ),
        )


class TenantIntegrationDryRunSyncView(TenantIntegrationBaseView):
    """POST-only "Run Dry-Run Sync" action for the Intune connector (#1258 WP4).

    Enqueues ``sync_tenant_intune(..., dry_run=True)`` against the saved
    configuration — environment-pinned or UI-managed; the run itself performs
    no writes. The per-tenant run guard refuses the enqueue while another
    Intune sync job is still pending or running, so repeated clicks never
    stack duplicate jobs. Authorization anchors at the exact target tenant,
    and the enqueue fires on transaction commit so the created ``Job`` row is
    always visible to the worker.
    """

    def post(self, request, *args, **kwargs):
        self.check_view_permission()
        if self.config_type != config_store.CONFIG_INTUNE:
            raise Http404(_("Dry-run sync is only available for the Intune connector."))
        if not self.can_change():
            raise PermissionDenied(_("You do not have permission to run a sync for this integration configuration."))
        if not self.resolved.configured or not self.resolved.enabled:
            messages.error(request, _("No enabled Intune configuration exists for this tenant."))
            return redirect(self.detail_url())
        tenant = self.tenant
        with intune_sync_run_guard(tenant.pk) as may_start:
            if not may_start:
                messages.error(request, _("An Intune sync is already queued or running for this tenant."))
                return redirect(self.detail_url())
            job = Job.objects.create(
                name=f"{INTUNE_JOB_NAME_PREFIX}{tenant.slug}",
                tenant=tenant,
                data={"tenant_slug": tenant.slug, "dry_run": True},
            )
            tenant_id, user_id, job_id = tenant.pk, request.user.pk, job.pk

            def _enqueue():
                async_task(
                    "assets.tasks.intune_sync.sync_tenant_intune",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    job_id=job_id,
                    dry_run=True,
                )

            transaction.on_commit(_enqueue)
        messages.success(request, _("Dry-run Intune sync enqueued (Job #%(pk)s).") % {"pk": job.pk})
        try:
            redirect_url = reverse("job_detail", kwargs={"pk": job.pk})
        except NoReverseMatch:
            redirect_url = self.detail_url()
        if request.headers.get("HX-Request") or getattr(request, "htmx", False):
            response = HttpResponse()
            response["HX-Redirect"] = redirect_url
            return response
        return redirect(redirect_url)
