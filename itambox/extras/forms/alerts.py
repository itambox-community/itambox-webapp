import re

from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Column, Fieldset, Layout, Row, Submit
from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.utils.translation import gettext_lazy as _

from core.forms import FilterForm, TenantScopedFormMixin
from core.managers import Scope, get_current_tenant
from core.validators import validate_external_url
from extras.models import (
    AlertRule,
    NotificationChannel,
    alert_rule_channel_scope_errors,
)
from itambox.middleware import get_current_user

from ._helpers import _resolve_nonadmin_write_tenant


class AlertRuleForm(TenantScopedFormMixin, forms.ModelForm):
    # Admin-visible tenant stays required once a Tenant row exists.
    tenant_required = True

    # Alert types whose threshold_value is a *days* horizon rather than a unit count.
    _DAYS_ALERT_TYPES = {
        AlertRule.ALERT_TYPE_UPCOMING_EOL,
        AlertRule.ALERT_TYPE_LICENSE_EXPIRY,
        AlertRule.ALERT_TYPE_RENEWAL_DUE,
        AlertRule.ALERT_TYPE_WARRANTY_EXPIRY,
        AlertRule.ALERT_TYPE_AUDIT_OVERDUE,
    }

    class Meta:
        model = AlertRule
        fields = [
            "name",
            "description",
            "alert_type",
            "threshold_value",
            "severity",
            "is_active",
            "is_muted",
            "renotify_interval_days",
            "channels",
            "tenant",
        ]
        widgets = {
            "channels": forms.SelectMultiple(attrs={"class": "form-select", "data-tom-select": ""}),
            "tenant": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = get_current_user()
        if user and not (user.is_superuser or (hasattr(user, "is_staff") and user.is_staff)):
            if "tenant" in self.fields:
                self.fields.pop("tenant")
            # Channel choices follow the active canonical read scope resolved by
            # the tenant-scoping manager — rebound per request so the dropdown
            # never lists channels outside the actor's scope.
            self.fields["channels"].queryset = NotificationChannel.objects.for_scope(Scope.current())

        # Make the threshold label/help reflect what the number actually means
        # for the selected alert type (days horizon vs. unit count).
        alert_type = (
            self.data.get("alert_type") or self.initial.get("alert_type") or getattr(self.instance, "alert_type", None)
        )
        threshold = self.fields["threshold_value"]
        if alert_type in self._DAYS_ALERT_TYPES:
            threshold.label = _("Days horizon")
            threshold.help_text = _("Alert when the date is within this many days.")
        elif alert_type == AlertRule.ALERT_TYPE_LOW_STOCK:
            threshold.label = _("Stock threshold (units)")
            threshold.help_text = _(
                "Alert when available stock is at or below this many units "
                "(per-item minimum quantity overrides this when set)."
            )
        else:
            threshold.help_text = _("Limit count or days horizon, depending on alert type.")

        self.fields["renotify_interval_days"].label = _("Re-notify every (days)")

        is_admin = bool(user and (user.is_superuser or getattr(user, "is_staff", False)))
        self.helper = FormHelper()
        layout_fields = [
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-8"),
                    Column("severity", css_class="col-md-4"),
                    css_class="row g-3",
                ),
                "description",
            ),
            Fieldset(
                _("Alert Configuration"),
                Row(
                    Column("alert_type", css_class="col-md-6"),
                    Column("threshold_value", css_class="col-md-6"),
                    css_class="row g-3",
                ),
                Row(
                    Column("renotify_interval_days", css_class="col-md-4"),
                    Column("is_active", css_class="col-md-4"),
                    Column("is_muted", css_class="col-md-4"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Notifications"),
                "channels",
            ),
        ]
        if is_admin:
            layout_fields.append(Row(Column("tenant", css_class="col-md-6"), css_class="row g-3"))
        layout_fields += [
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Alert Rule"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:alertrule_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        ]
        self.helper.layout = Layout(*layout_fields)

    def clean(self):
        cleaned_data = super().clean()
        _resolve_nonadmin_write_tenant(self, get_current_user())
        self._validate_channel_scope(cleaned_data)
        return cleaned_data

    def _validate_channel_scope(self, cleaned_data):
        """Reject channel attachments that can never deliver for this rule.

        A rule notifies only through channels of its own scope: a tenant rule
        through its own tenant's channels, a platform-wide rule through
        platform-wide channels. Without this guard such an attachment is
        accepted and then silently never delivers (issue #567, WP3/WP5).
        """
        channels = cleaned_data.get("channels")
        if not channels:
            return
        effective_tenant = cleaned_data.get("tenant")
        if "tenant" not in self.fields:
            # Non-admin writes carry no tenant field: an edit keeps the
            # record's tenant and a create is bound to the active tenant
            # scope (see ``_resolve_nonadmin_write_tenant``).
            effective_tenant = self.instance.tenant if self.instance.pk else get_current_tenant()
        errors = alert_rule_channel_scope_errors(channels, effective_tenant.pk if effective_tenant else None)
        if errors:
            raise forms.ValidationError({"channels": errors})

    def save(self, commit=True):
        instance = super().save(commit=False)
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            instance.tenant = tenant
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class NotificationChannelForm(TenantScopedFormMixin, forms.ModelForm):
    """Channel config via typed, per-type fields rather than a raw JSON blob.

    The model stores everything in a single ``config`` JSONField, but users
    should never have to hand-build that JSON. We expose friendly fields
    (webhook URL, recipient list, recipient users) and assemble ``config``
    on save. ``form-toggles.ts`` shows only the fields relevant to the
    selected channel type.
    """

    # Admin-visible tenant stays required once a Tenant row exists.
    tenant_required = True

    webhook_url = forms.URLField(
        required=False,
        label=_("Incoming webhook URL"),
        widget=forms.URLInput(attrs={"placeholder": "https://hooks.slack.com/services/..."}),
        help_text=_("Paste the incoming-webhook URL from Slack or Microsoft Teams."),
    )
    email_recipients = forms.CharField(
        required=False,
        label=_("Recipient email addresses"),
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "alice@example.com, bob@example.com"}),
        help_text=_("Comma- or newline-separated email addresses."),
    )
    in_app_recipient_users = forms.ModelMultipleChoiceField(
        required=False,
        queryset=None,
        label=_("Specific recipients"),
        widget=forms.SelectMultiple(attrs={"class": "form-select", "data-tom-select": ""}),
        help_text=_("Optional. Leave empty to notify every member of this channel's tenant."),
    )

    field_order = [
        "name",
        "channel_type",
        "webhook_url",
        "email_recipients",
        "in_app_recipient_users",
        "enabled",
        "tenant",
    ]

    class Meta:
        model = NotificationChannel
        fields = ["name", "channel_type", "enabled", "tenant"]
        widgets = {
            "channel_type": forms.Select(attrs={"class": "form-select"}),
            "tenant": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        User = get_user_model()

        user = get_current_user()
        is_admin = bool(user and (user.is_superuser or getattr(user, "is_staff", False)))

        # Scope the in-app recipient choices: admins see everyone, tenant
        # users see only their own tenant's members.
        if is_admin:
            self.fields["in_app_recipient_users"].queryset = User.objects.filter(is_active=True)
        else:
            tenant = get_current_tenant()
            if tenant:
                self.fields["in_app_recipient_users"].queryset = User.objects.filter(
                    asset_holder_profiles__tenant=tenant, is_active=True
                ).distinct()
            else:
                self.fields["in_app_recipient_users"].queryset = User.objects.none()
            if "tenant" in self.fields:
                self.fields.pop("tenant")

        # Pre-fill typed fields from the stored config JSON (edit view).
        config = (self.instance.config or {}) if self.instance else {}
        if config:
            self.initial.setdefault("webhook_url", config.get("webhook_url", ""))
            recipients = config.get("recipients") or []
            if recipients:
                self.initial.setdefault("email_recipients", "\n".join(recipients))
            recipient_users = config.get("recipient_users") or []
            if recipient_users:
                self.initial.setdefault("in_app_recipient_users", recipient_users)

    def clean(self):

        cleaned = super().clean()
        channel_type = cleaned.get("channel_type")
        config = {}

        if channel_type == NotificationChannel.TYPE_EMAIL:
            raw = cleaned.get("email_recipients") or ""
            parts = [p.strip() for p in re.split(r"[,\n;]+", raw) if p.strip()]
            if not parts:
                self.add_error("email_recipients", _("Enter at least one recipient email address."))
            else:
                bad = []
                for addr in parts:
                    try:
                        validate_email(addr)
                    except DjangoValidationError:
                        bad.append(addr)
                if bad:
                    self.add_error(
                        "email_recipients",
                        _("Invalid email address(es): %(bad)s") % {"bad": ", ".join(bad)},
                    )
                else:
                    config["recipients"] = parts

        elif channel_type in (NotificationChannel.TYPE_SLACK, NotificationChannel.TYPE_TEAMS):
            url = (cleaned.get("webhook_url") or "").strip()
            if not url:
                self.add_error("webhook_url", _("This channel type requires an incoming webhook URL."))
            else:
                # SSRF guard: apply the same boundary check used by WebhookEndpoint.clean
                # and the DRF serializer so the UI form cannot persist a loopback/
                # private/metadata URL.
                try:
                    validate_external_url(url)
                except DjangoValidationError as exc:
                    self.add_error("webhook_url", exc.message)
                else:
                    config["webhook_url"] = url

        elif channel_type == NotificationChannel.TYPE_IN_APP:
            users = cleaned.get("in_app_recipient_users")
            if users:
                config["recipient_users"] = [u.pk for u in users]
            # Empty is valid — delivery falls back to all tenant members.

        self._assembled_config = config
        _resolve_nonadmin_write_tenant(self, get_current_user())
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.config = getattr(self, "_assembled_config", {}) or {}
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            instance.tenant = tenant
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class AlertRuleFilterForm(FilterForm):
    from extras.filters import AlertRuleFilterSet

    filterset_class = AlertRuleFilterSet


class AlertLogFilterForm(FilterForm):
    from extras.filters import AlertLogFilterSet

    filterset_class = AlertLogFilterSet


class NotificationChannelFilterForm(FilterForm):
    from extras.filters import NotificationChannelFilterSet

    filterset_class = NotificationChannelFilterSet
