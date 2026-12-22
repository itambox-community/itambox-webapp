import datetime

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

import inventory.forms as _inventory_forms
from assets.models import Asset, StatusLabel
from core.forms.base import TenantScopedFormMixin
from organization.models import AssetHolder, Location

AccessoryCheckoutForm = _inventory_forms.AccessoryCheckoutForm
BaseCheckoutForm = _inventory_forms.BaseCheckoutForm
ConsumableCheckoutForm = _inventory_forms.ConsumableCheckoutForm
KitCheckoutForm = _inventory_forms.KitCheckoutForm


class AssetCheckOutForm(TenantScopedFormMixin, forms.Form):
    TARGET_CHOICES = [
        ("holder", _("Asset Holder")),
        ("location", _("Location")),
        ("asset", _("Asset")),
    ]

    target_type = forms.ChoiceField(
        choices=TARGET_CHOICES, widget=forms.Select(attrs={"class": "form-select"}), label=_("Assign to")
    )
    asset_holder = forms.ModelChoiceField(
        queryset=AssetHolder.objects.all().order_by("last_name", "first_name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Asset Holder"),
    )
    location = forms.ModelChoiceField(
        queryset=Location.objects.all().select_related("site").order_by("site__name", "name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Location"),
    )
    asset_target = forms.ModelChoiceField(
        queryset=Asset.issuable().order_by("name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Parent Asset"),
    )
    status = forms.ModelChoiceField(
        queryset=StatusLabel.objects.filter(type="deployed").order_by("name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Status"),
    )
    checkout_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        label=_("Checkout Date"),
    )
    expected_checkin = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        label=_("Expected Checkin Date"),
    )
    notes = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "class": "form-control"}), required=False, label=_("Notes")
    )

    def clean(self):
        cleaned_data = super().clean()
        target_type = cleaned_data.get("target_type")
        holder = cleaned_data.get("asset_holder")
        location = cleaned_data.get("location")
        asset_target = cleaned_data.get("asset_target")

        if target_type == "holder" and not holder:
            raise ValidationError(_("Must select an Asset Holder."), code="holder_required")
        if target_type == "location" and not location:
            raise ValidationError(_("Must select a Location."), code="location_required")
        if target_type == "asset" and not asset_target:
            raise ValidationError(_("Must select an Asset."), code="asset_required")
        if not target_type:
            raise ValidationError(_("Must select a target type."), code="target_type_required")
        return cleaned_data

    def __init__(self, *args, **kwargs):
        asset = kwargs.pop("asset", None)
        super().__init__(*args, **kwargs)
        if asset:
            self.fields["asset_target"].queryset = Asset.issuable().exclude(pk=asset.pk).order_by("name")
            if asset.tenant:
                # unscoped-objects: explicitly scoped to the target asset's tenant
                self.fields["asset_holder"].queryset = AssetHolder.objects.filter(tenant=asset.tenant).order_by(
                    "last_name", "first_name"
                )
                # unscoped-objects: explicitly scoped to the target asset's tenant
                self.fields["location"].queryset = (
                    Location.objects.filter(tenant=asset.tenant).select_related("site").order_by("site__name", "name")
                )

        initial_status = StatusLabel.objects.filter(type="deployed").first()
        if initial_status:
            self.fields["status"].initial = initial_status

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            "target_type",
            "asset_holder",
            "location",
            "asset_target",
            "status",
            "checkout_date",
            "expected_checkin",
            "notes",
        )


class AssetCheckInForm(TenantScopedFormMixin, forms.Form):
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
        required=False, widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}), label=_("Checkin Date")
    )
    notes = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "class": "form-control"}), required=False, label=_("Notes")
    )

    def __init__(self, *args, **kwargs):
        asset = kwargs.pop("asset", None)
        super().__init__(*args, **kwargs)

        initial_status = None
        if asset:
            active_assignment = asset.active_assignment
            if active_assignment:
                initial_status = active_assignment.pre_checkout_status
            if not initial_status:
                initial_status = StatusLabel.objects.filter(type="deployable").first()
            if asset.tenant:
                # unscoped-objects: explicitly scoped to the target asset's tenant
                self.fields["location"].queryset = (
                    Location.objects.filter(tenant=asset.tenant).select_related("site").order_by("site__name", "name")
                )
        else:
            initial_status = StatusLabel.objects.filter(type="deployable").first()

        if initial_status:
            self.fields["status"].initial = initial_status

        self.fields["checkin_date"].initial = datetime.date.today()

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            "status",
            "location",
            "checkin_date",
            "notes",
        )
