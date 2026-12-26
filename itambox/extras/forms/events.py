import json as _json

from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Column, Fieldset, Layout, Row, Submit
from django import forms
from django.templatetags.static import static
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from core.forms import TenantScopedFormMixin
from core.managers import Scope
from extras.models import (
    Event,
    EventRule,
    WebhookEndpoint,
)
from extras.models.event_catalog import LEGACY_WITHDRAWN_ERROR, validate_rule_conditions
from itambox.middleware import get_current_user

from ._helpers import _resolve_nonadmin_write_tenant, logged_content_types

SLACK_PAYLOAD_PRESET = _json.dumps(
    {
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "ITAMbox Event: {{ event }}"}},
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": "*Model:*\n{{ model }}"},
                    {"type": "mrkdwn", "text": "*Object ID:*\n{{ object_id }}"},
                ],
            },
            {"type": "section", "text": {"type": "mrkdwn", "text": "```{{ data | tojson }}```"}},
        ]
    },
    indent=2,
)

TEAMS_PAYLOAD_PRESET = _json.dumps(
    {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "type": "AdaptiveCard",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": "ITAMbox Event: {{ event }}",
                            "weight": "Bolder",
                            "size": "Medium",
                        },
                        {
                            "type": "FactSet",
                            "facts": [
                                {"title": "Model", "value": "{{ model }}"},
                                {"title": "Object ID", "value": "{{ object_id }}"},
                            ],
                        },
                        {"type": "TextBlock", "text": "```{{ data | tojson }}```", "wrap": True},
                    ],
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "version": "1.2",
                },
            }
        ],
    },
    indent=2,
)

PAYLOAD_PRESET_CHOICES = [
    ("", _("Custom")),
    ("slack", _("Slack Block Kit")),
    ("teams", _("Microsoft Teams (Adaptive Card)")),
]

PRESET_PAYLOADS = {
    "slack": SLACK_PAYLOAD_PRESET,
    "teams": TEAMS_PAYLOAD_PRESET,
}

_EVENT_RULE_CONDITIONS_WITHDRAWN_MESSAGE = _(LEGACY_WITHDRAWN_ERROR)
_CONDITIONS_EXAMPLE = (
    '{"version": 1, "match": "all", "predicates": [{"field": "status", "op": "changed_to", "value": "retired"}]}'
)


class WebhookEndpointForm(TenantScopedFormMixin, forms.ModelForm):
    # Admin-visible tenant stays required once a Tenant row exists.
    tenant_required = True

    payload_preset = forms.ChoiceField(
        choices=PAYLOAD_PRESET_CHOICES,
        required=False,
        label=_("Payload Preset"),
        help_text=_("Select a preset to pre-fill the payload template above"),
    )

    class Meta:
        model = WebhookEndpoint
        fields = [
            "name",
            "url",
            "http_method",
            "headers",
            "payload_preset",
            "payload_profile",
            "secret",
            "enabled",
            "retry_count",
            "retry_backoff",
            "tenant",
        ]
        widgets = {
            "headers": forms.Textarea(attrs={"rows": 4}),
            "tenant": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = get_current_user()
        is_admin = bool(user and (user.is_superuser or getattr(user, "is_staff", False)))
        if not is_admin and "tenant" in self.fields:
            self.fields.pop("tenant")

        if self.instance and self.instance.headers:
            self.initial["headers"] = _json.dumps(self.instance.headers, indent=2)

        # BUG FIX: show the decrypted secret on edit so we don't re-encrypt
        # the stored "enc$..." ciphertext as if it were a plaintext value.
        if self.instance and self.instance.pk and self.instance.secret:
            self.initial["secret"] = self.instance.secret_decrypted

        self.helper = FormHelper()
        tenant_row = (
            Row(
                Column("tenant", css_class="col-md-6"),
                css_class="row g-3",
            )
            if is_admin
            else None
        )
        layout_fields = [
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-6"),
                    Column("url", css_class="col-md-6"),
                    css_class="row g-3",
                ),
                Row(
                    Column("http_method", css_class="col-md-4"),
                    Column("enabled", css_class="col-md-4"),
                    Column("secret", css_class="col-md-4"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Payload"),
                "payload_profile",
                "payload_preset",
                "headers",
            ),
            Fieldset(
                _("Retry"),
                Row(
                    Column("retry_count", css_class="col-md-6"),
                    Column("retry_backoff", css_class="col-md-6"),
                    css_class="row g-3",
                ),
            ),
        ]
        if tenant_row is not None:
            layout_fields.append(tenant_row)
        layout_fields += [
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Webhook Endpoint"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:webhookendpoint_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        ]
        self.helper.layout = Layout(*layout_fields)

    def clean(self):
        cleaned = super().clean()
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            # Bind the active tenant before model validation so a non-admin can
            # never create a system-wide endpoint (tenant=None).
            self.instance.tenant = tenant
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            instance.tenant = tenant
        if commit:
            instance.save()
            self.save_m2m()
        return instance

    def clean_headers(self):
        data = self.cleaned_data["headers"]
        if isinstance(data, str):
            try:
                return _json.loads(data)
            except _json.JSONDecodeError as exc:
                raise forms.ValidationError(_("Headers must be valid JSON.")) from exc
        return data


class EventRuleForm(TenantScopedFormMixin, forms.ModelForm):
    # Admin-visible tenant stays required once a Tenant row exists.
    tenant_required = True

    events = forms.MultipleChoiceField(
        choices=Event.ACTION_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        label=_("Trigger Events"),
        help_text=_("Fire this rule when any of the selected change types occur on the target model."),
    )
    payload_preset = forms.ChoiceField(
        choices=PAYLOAD_PRESET_CHOICES,
        required=False,
        label=_("Payload Preset"),
        help_text=_("Select a preset to pre-fill the action config"),
    )

    class Meta:
        model = EventRule
        fields = [
            "name",
            "model",
            "events",
            "action_type",
            "webhook",
            "conditions",
            "action_config",
            "enabled",
            "tenant",
        ]
        widgets = {
            "conditions": forms.Textarea(
                attrs={
                    "rows": 6,
                    "class": "font-monospace",
                    "spellcheck": "false",
                    "data-condition-editor": "json",
                    "placeholder": _CONDITIONS_EXAMPLE,
                }
            ),
            "action_config": forms.Textarea(attrs={"rows": 4}),
            "tenant": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = get_current_user()
        is_admin = bool(user and (user.is_superuser or getattr(user, "is_staff", False)))
        if not is_admin and "tenant" in self.fields:
            self.fields.pop("tenant")

        # Only models that emit Events are selectable — others would never trigger the rule.
        self.fields["model"].queryset = logged_content_types()
        self.fields["model"].label = _("Target Model")
        self.fields["webhook"].queryset = WebhookEndpoint.objects.for_scope(Scope.current()).filter(enabled=True)
        self.fields["webhook"].label = _("Webhook Endpoint")
        self.fields["webhook"].help_text = _(
            "Required for Webhook rules. Manage endpoints under Webhook Endpoints. "
            'Leave blank only if you supply a "url" in Action Configuration below.'
        )
        self.fields["conditions"].required = False
        self.fields["conditions"].label = _("Conditions")
        self.fields["conditions"].help_text = _(
            "Optional structured conditions JSON (version 1). Leave blank for an unconditional rule. "
            "Use match all/any with 1-10 predicates from the field catalog for the target model."
        )
        self.fields["action_config"].required = False
        if self.instance and self.instance.pk:
            if self.instance.events:
                self.initial["events"] = self.instance.events
            if self.instance.conditions:
                self.initial["conditions"] = _json.dumps(self.instance.conditions, indent=2)
            if self.instance.action_config:
                self.initial["action_config"] = _json.dumps(self.instance.action_config, indent=2)

        conditions_docs_url = static("docs/usage/event-rule-conditions.html") + "#version-1-schema"
        if self.instance and self.instance.pk and self.instance.conditions_withdrawn:
            conditions_block = format_html(
                '<div class="alert alert-warning" role="alert">{}</div><p class="form-text">{}</p>',
                _(
                    "These legacy conditions are preserved read-only in meaning and will not dispatch. "
                    "Rewrite them as a version 1 document or clear the field to migrate this rule."
                ),
                _("A non-empty conditions object without integer version 1 is withdrawn and fails closed."),
            )
        elif self.instance and self.instance.pk and self.instance.conditions:
            conditions_block = format_html(
                '<div class="alert alert-info" role="status">{}</div>',
                _("This rule uses version 1 structured conditions validated against the target model field catalog."),
            )
        else:
            conditions_block = format_html(
                '<div class="alert alert-secondary" role="status">{}</div>'
                '<pre class="bg-light border rounded p-3 small">{}</pre>',
                _(
                    "Optional: enter a version 1 conditions document to filter events. "
                    "Leave blank or {} for every subscribed event."
                ),
                _CONDITIONS_EXAMPLE,
            )
        conditions_help = format_html(
            '<a href="{}">{}</a>',
            conditions_docs_url,
            _("Read the Event Rule conditions documentation and field catalog."),
        )

        self.helper = FormHelper()
        layout_fields = [
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-6"),
                    Column("enabled", css_class="col-md-6"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Trigger"),
                Row(
                    Column("model", css_class="col-md-6"),
                    Column("action_type", css_class="col-md-6"),
                    css_class="row g-3",
                ),
                "events",
            ),
            Fieldset(
                _("Conditions"),
                HTML(conditions_block),
                "conditions",
                HTML(conditions_help),
            ),
            Fieldset(
                _("Action"),
                "webhook",
                "payload_preset",
                "action_config",
            ),
        ]
        if is_admin:
            layout_fields.append(Row(Column("tenant", css_class="col-md-6"), css_class="row g-3"))
        layout_fields += [
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Event Rule"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:eventrule_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        ]
        self.helper.layout = Layout(*layout_fields)

    def clean_conditions(self):
        if self.instance and self.instance.pk and self.add_prefix("conditions") not in self.data:
            return self.instance.conditions

        data = self.cleaned_data.get("conditions")
        if isinstance(data, str):
            if not data.strip():
                data = {}
            else:
                try:
                    data = _json.loads(data)
                except _json.JSONDecodeError as exc:
                    raise forms.ValidationError(_("Conditions must be valid JSON.")) from exc
        return data or {}

    def _effective_rule_tenant(self, cleaned):
        if "tenant" in self.fields:
            # The exposed tenant field is authoritative, including an explicit blank (global) value.
            return cleaned.get("tenant")
        if self.instance and self.instance.pk:
            return self.instance.tenant
        if self.instance and self.instance.tenant_id:
            return self.instance.tenant
        # Non-admin creates cannot submit a tenant; the write path binds the active scope.
        return Scope.current().tenant

    def _validate_conditions(self, cleaned):
        conditions = cleaned.get("conditions")
        if conditions is None:
            return
        model = cleaned.get("model")
        if model is None and self.instance and self.instance.model_id:
            model = self.instance.model
        tenant = self._effective_rule_tenant(cleaned)
        events = cleaned.get("events")
        if events is None and self.instance and self.instance.pk:
            events = self.instance.events
        existing = self.instance.conditions if self.instance and self.instance.pk else None
        errors = validate_rule_conditions(
            conditions,
            model,
            events=events,
            tenant_id=getattr(tenant, "pk", None),
            tenant_slug=getattr(tenant, "slug", None),
            existing_conditions=existing,
            has_existing=bool(self.instance and self.instance.pk),
        )
        for error in errors:
            self.add_error("conditions", error)

    def clean_action_config(self):
        data = self.cleaned_data["action_config"]
        if isinstance(data, str):
            if not data.strip():
                return {}
            try:
                return _json.loads(data)
            except _json.JSONDecodeError as exc:
                raise forms.ValidationError(_("Action config must be valid JSON.")) from exc
        return data or {}

    def clean(self):
        cleaned = super().clean()
        action_type = cleaned.get("action_type")
        if action_type == EventRule.ACTION_WEBHOOK:
            config = cleaned.get("action_config") or {}
            if not cleaned.get("webhook") and not config.get("url"):
                self.add_error(
                    "webhook",
                    'Select a Webhook Endpoint (or provide a "url" in Action Configuration) for a Webhook rule.',
                )
        self._validate_conditions(cleaned)
        return cleaned
