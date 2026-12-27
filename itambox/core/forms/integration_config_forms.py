"""Admin Config UI form machinery for integration configuration (#1258 WP3).

The base form implements the write-only secret contract shared by every
per-tenant connector form and the install-wide auto-approval form:

- secret inputs are never re-rendered (``render_value=False``); a blank secret
  input preserves the stored ciphertext, a typed value rotates it, and an
  explicit ``clear_<field>`` checkbox removes it;
- persistence splits the payload through :func:`core.config_store.split_secrets`
  so ``settings_data`` never carries secret material, and stores secrets via
  ``TenantIntegrationConfig.set_secrets`` whose ``secrets_version`` bump is the
  non-secret audit signal in the ``ObjectChange`` diff;
- ``enabled`` is a row column and never part of the config payload.

Forms are keyed by ``(tenant, config_type)`` rather than by row primary key
because environment-pinned entries have no database row at all; the views
resolve the target row (if any) and hand it in as ``row``.
"""

from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Layout, Submit
from django import forms
from django.utils.translation import gettext_lazy as _

from core import config_store


def _is_empty(value):
    """Whether a cleaned value means "not provided" when building a payload.

    Explicit ``False``/``0`` are meaningful configuration values and are kept;
    only absent text/structurals are dropped so runtime defaults keep applying
    exactly like they do for environment entries that omit the key.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return not value
    return False


class IntegrationConfigFormBase(forms.Form):
    """Base class for every integration config form.

    Subclasses declare ``config_type``, their fields (field names are the
    config keys the runtime consumers read), ``secret_fields`` and optionally
    ``superuser_only_fields`` (rendered and honored only for superusers).
    """

    config_type = None
    secret_fields = ()
    superuser_only_fields = ()

    enabled = forms.BooleanField(required=False, initial=True, label=_("Enabled"))

    def __init__(self, *args, tenant=None, row=None, user=None, cancel_url=None, **kwargs):
        self.tenant = tenant
        self.row = row
        self.user = user
        super().__init__(*args, **kwargs)
        self._apply_initial_from_row()
        self._build_helper(cancel_url=cancel_url)

    # --- initial values ---------------------------------------------------

    def _apply_initial_from_row(self):
        """Prefill non-secret fields from the stored row on edit.

        Secret fields are write-only and are never prefilled; their stored
        values stay encrypted until the operator rotates or clears them.
        """
        if self.row is None or self.row.pk is None:
            return
        settings_data = self.row.settings_data if isinstance(self.row.settings_data, dict) else {}
        for name in self.fields:
            if name in self.secret_fields or name.startswith("clear_"):
                continue
            if name == "enabled":
                self.initial.setdefault(name, self.row.enabled)
            elif name in settings_data:
                self.initial.setdefault(name, settings_data[name])

    def _stored_secret_keys(self):
        """Uppercased keys of the secrets currently stored on the row."""
        if self.row is None or self.row.pk is None:
            return set()
        return {key.upper() for key in self.row.get_secrets()}

    @property
    def is_superuser(self):
        return bool(self.user is not None and getattr(self.user, "is_superuser", False))

    # --- crispy layout ----------------------------------------------------

    def _build_helper(self, *, cancel_url=None):
        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = True
        self.helper.form_id = "integration-config-form"
        layout_fields = [
            name for name in self.fields if not (name in self.superuser_only_fields and not self.is_superuser)
        ]
        self.helper.layout = Layout(*layout_fields)
        self.helper.layout.append(HTML('<div class="mt-4"></div>'))
        self.helper.layout.append(Submit("submit", _("Save"), css_class="btn btn-primary"))
        if cancel_url:
            self.helper.layout.append(
                HTML(
                    f'<a href="{cancel_url}" class="btn btn-outline-secondary ms-2" '
                    f'data-no-dirty-track="true">{_("Cancel")}</a>'
                )
            )

    # --- payload building -------------------------------------------------

    def build_payload(self):
        """The config payload from cleaned data (settings plus typed secrets).

        Blank secret inputs contribute nothing; the diagnostics merge and
        :meth:`apply_to_row` resolve the stored value in memory instead.
        """
        payload = {}
        for name in self.fields:
            if name == "enabled" or name.startswith("clear_"):
                continue
            value = self.cleaned_data.get(name)
            if _is_empty(value):
                continue
            payload[name] = value
        return payload

    def preserve_protected_fields(self, payload, row):
        """Hook to adjust the payload before persistence (superuser-only keys)."""
        return payload

    def apply_to_row(self, row):
        """Write the cleaned payload onto ``row``; the caller saves it.

        Secret semantics: a blank input preserves the stored value, a typed
        value rotates it, and the clear checkbox removes it. Key matching is
        case-insensitive so a rotated key never leaves a stale case-variant
        behind. ``set_secrets`` bumps ``secrets_version`` only on actual
        change, which keeps the ``ObjectChange`` diff meaningful.
        """
        payload = self.preserve_protected_fields(self.build_payload(), row)
        settings_data, _secrets = config_store.split_secrets(self.config_type, payload)
        merged = dict(row.get_secrets()) if row.pk else {}
        for name in self.secret_fields:
            self._merge_secret_field(merged, name)
        row.settings_data = settings_data
        row.enabled = bool(self.cleaned_data.get("enabled"))
        row.set_secrets(merged)
        return row

    def _merge_secret_field(self, merged, name):
        if self.cleaned_data.get(f"clear_{name}"):
            self._drop_secret_key(merged, name)
            return
        value = self.cleaned_data.get(name)
        if _is_empty(value):
            return  # blank input preserves the stored secret
        self._drop_secret_key(merged, name)
        merged[name] = value

    @staticmethod
    def _drop_secret_key(merged, name):
        for key in list(merged):
            if key.upper() == name.upper():
                del merged[key]


class RequisitionAutoApprovalForm(IntegrationConfigFormBase):
    """Install-wide requisition auto-approval thresholds (superuser-only).

    Thresholds are non-negative integers; an absent key means no auto-approval
    for that object type, mirroring the environment contract
    (``ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS``).
    """

    config_type = config_store.CONFIG_REQUISITION_AUTO_APPROVAL

    accessory = forms.IntegerField(
        required=False,
        min_value=0,
        label=_("Accessory threshold"),
        help_text=_("Auto-approve accessory requests up to this unit count. Leave empty to disable."),
    )
    consumable = forms.IntegerField(
        required=False,
        min_value=0,
        label=_("Consumable threshold"),
        help_text=_("Auto-approve consumable requests up to this unit count. Leave empty to disable."),
    )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("enabled") and _is_empty(cleaned.get("accessory")) and _is_empty(cleaned.get("consumable")):
            self.add_error("accessory", _("Set at least one threshold or disable the configuration."))
        return cleaned
