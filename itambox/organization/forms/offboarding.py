"""Forms for the actionable offboarding workflow on an AssetHolder (#1255)."""

from __future__ import annotations

import datetime

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from assets.models import StatusLabel
from core.forms import TenantScopedFormMixin
from organization.models import Location


class OffboardingBulkCheckInForm(TenantScopedFormMixin, forms.Form):
    """Batch-wide check-in options applied to the holder's selected assets."""

    status = forms.ModelChoiceField(
        queryset=StatusLabel.objects.exclude(type="deployed").order_by("name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Status"),
    )
    location = forms.ModelChoiceField(
        queryset=Location.objects.all().select_related("site").order_by("site__name", "name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Location"),
    )
    checkin_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        label=_("Checkin Date"),
    )
    notes = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        required=False,
        label=_("Notes"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        initial_status = StatusLabel.objects.filter(type="deployable").first()
        if initial_status:
            self.fields["status"].initial = initial_status
        self.fields["checkin_date"].initial = datetime.date.today()
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout("status", "location", "checkin_date", "notes")


class OffboardingReclaimForm(TenantScopedFormMixin, forms.Form):
    """Reclaim selected license seats and/or SaaS subscription assignments."""

    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        required=False,
        label=_("Reason"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout("reason")


class OffboardingCustodyActionForm(TenantScopedFormMixin, forms.Form):
    """Close or flag selected pending custody receipts with a reason/note."""

    ACTION_CLOSE = "close"
    ACTION_FLAG = "flag"
    ACTION_CHOICES = (
        (ACTION_CLOSE, _("Close (supersede)")),
        (ACTION_FLAG, _("Flag for review")),
    )

    action = forms.ChoiceField(
        choices=ACTION_CHOICES,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Action"),
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        required=False,
        label=_("Reason"),
    )
    note = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        required=False,
        label=_("Note"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout("action", "reason", "note")

    def clean(self):
        cleaned = super().clean()
        action = cleaned.get("action")
        text = (cleaned.get("reason") or cleaned.get("note") or "").strip()
        if not text:
            raise ValidationError(_("A reason or note is required."))
        cleaned["note"] = text
        cleaned["reason"] = text
        cleaned["action"] = action
        return cleaned
