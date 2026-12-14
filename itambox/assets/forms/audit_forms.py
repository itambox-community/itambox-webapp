from crispy_forms.helper import FormHelper
from crispy_forms.layout import Field, Layout
from django import forms
from django.utils.translation import gettext_lazy as _

from assets.models import StatusLabel
from core.forms.base import TenantScopedFormMixin
from organization.models import Location


class AssetAuditConfirmForm(TenantScopedFormMixin, forms.Form):
    """Modal form for standalone asset verification (detail-page 'Verify Physical Presence')."""

    location = forms.ModelChoiceField(
        queryset=Location.objects.all().order_by("name"),
        required=True,
        label=_("Observed Location"),
        help_text=_("Where did you physically find this asset right now?"),
        widget=forms.Select(attrs={"class": "form-select", "data-tom-select": ""}),
    )
    status = forms.ModelChoiceField(
        queryset=StatusLabel.objects.exclude(type=StatusLabel.TYPE_ARCHIVED).order_by("name"),
        required=True,
        label=_("Observed Status"),
        widget=forms.Select(attrs={"class": "form-select", "data-tom-select": ""}),
    )
    notes = forms.CharField(
        required=False,
        label=_("Notes (optional)"),
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )

    def __init__(self, *args, asset=None, **kwargs):
        super().__init__(*args, **kwargs)
        if asset:
            self.fields["location"].initial = asset.location_id
            self.fields["status"].initial = asset.status_id
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Field("location"),
            Field("status"),
            Field("notes"),
        )


# Legacy ModelForm kept for API/compliance barcode views — not used by the detail modal.
class AuditSessionForm(TenantScopedFormMixin, forms.Form):
    pass  # defined in compliance.forms_audit; imported from there
