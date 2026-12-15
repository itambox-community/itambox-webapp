from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Column, Fieldset, Layout, Row, Submit
from django import forms
from django.utils.translation import gettext_lazy as _

from core.forms import FilterForm, TenantScopedFormMixin
from core.managers import Scope
from extras.models import (
    NotificationChannel,
    ReportTemplate,
    ScheduledReport,
)
from itambox.middleware import get_current_user

from ._helpers import _resolve_nonadmin_write_tenant


class ReportTemplateForm(TenantScopedFormMixin, forms.ModelForm):
    COLUMN_CHOICES = [
        # Asset Inventory Summary Columns
        ("asset_tag", _("Asset Tag")),
        ("name", _("Asset Name")),
        ("manufacturer", _("Manufacturer")),
        ("model", _("Model")),
        ("serial_number", _("Serial Number")),
        ("status", _("Status Label")),
        ("location", _("Location")),
        ("assigned_to", _("Asset Holder")),
        ("purchase_cost", _("Purchase Cost")),
        ("purchase_date", _("Purchase Date")),
        ("warranty_months", _("Warranty (Months)")),
        # License Utilization Columns
        ("license_name", _("License Name")),
        ("software", _("Software")),
        ("seats", _("Total Seats")),
        ("assigned_seats", _("Assigned Seats")),
        ("available_seats", _("Available Seats")),
        ("utilization_rate", _("Utilization Rate")),
        # Subscription Renewals Columns
        ("subscription_name", _("Subscription Name")),
        ("supplier", _("Supplier")),
        ("agreement_entitled_quantity", _("Agreement Entitled Quantity")),
        ("billing_cycle", _("Billing Cycle")),
        ("cost", _("Cost")),
        ("end_date", _("End Date")),
        # Asset Maintenance Columns
        ("maintenance_asset", _("Asset")),
        ("maintenance_type", _("Type")),
        ("maintenance_status", _("Status")),
        ("maintenance_cost", _("Cost")),
        ("maintenance_start_date", _("Start Date")),
        ("maintenance_completion_date", _("Completion Date")),
        ("maintenance_downtime", _("Downtime (Days)")),
        # Asset Depreciation Columns
        ("salvage_value", _("Salvage Value")),
        ("depreciation_months", _("Depreciation Lifespan (Months)")),
        ("current_value", _("Depreciated Value")),
        # Software Inventory Columns
        ("software_name", _("Software Product")),
        ("version", _("Version")),
        ("category", _("Category")),
        ("license_type", _("License Type")),
        ("installed_count", _("Installed Count")),
        # Contract Renewals & Expirations Columns
        ("contract_number", _("Contract #")),
        ("contract_name", _("Contract Name")),
        ("contract_type", _("Contract Type")),
        ("contract_status", _("Contract Status")),
        ("contract_supplier", _("Supplier")),
        ("contract_start_date", _("Start Date")),
        ("contract_end_date", _("End Date")),
        ("contract_renewal_date", _("Renewal Date")),
        ("contract_days_until_expiry", _("Days Until Expiry")),
        ("contract_cost", _("Contract Cost")),
        ("contract_billing_cycle", _("Billing Cycle")),
        ("contract_auto_renew", _("Auto-Renew")),
        ("contract_covered_assets", _("Covered Assets")),
        ("contract_sla_response_time", _("SLA Response Time")),
        ("contract_sla_resolution_time", _("SLA Resolution Time")),
        ("contract_coverage_hours", _("Coverage Hours")),
        # Warranty Expiration Columns
        ("warranty_asset", _("Asset")),
        ("warranty_type", _("Warranty Type")),
        ("warranty_supplier", _("Supplier")),
        ("warranty_start_date", _("Start Date")),
        ("warranty_end_date", _("End Date")),
        ("warranty_days_remaining", _("Days Remaining")),
        ("warranty_status", _("Status")),
        ("warranty_cost", _("Warranty Cost")),
        ("warranty_reference", _("Reference")),
        # Asset Disposal & End-of-Life Columns
        ("disposal_asset", _("Asset")),
        ("disposal_status", _("Disposal Status")),
        ("disposal_cancelled_at", _("Cancelled At")),
        ("disposal_cancelled_by", _("Cancelled By")),
        ("disposal_cancellation_reason", _("Disposal cancellation reason")),
        ("disposal_date", _("Disposal Date")),
        ("disposal_method", _("Disposal Method")),
        ("disposal_sanitization_method", _("Data Sanitization Method")),
        ("disposal_sanitization_certificate", _("Sanitization Certificate")),
        ("disposal_sanitized_by", _("Sanitized By")),
        ("disposal_recipient", _("Recipient")),
        ("disposal_proceeds", _("Proceeds")),
        ("disposal_weee_compliant", _("WEEE Compliant")),
        ("disposal_notes", _("Notes")),
        # Hardware Inventory (Accessories, Consumables, Components) Columns
        ("hw_item_type", _("Item Type")),
        ("hw_name", _("Name")),
        ("hw_manufacturer", _("Manufacturer")),
        ("hw_category", _("Category")),
        ("hw_part_number", _("Part Number")),
        ("hw_total_stock", _("Total Stock")),
        ("hw_available", _("Available")),
        ("hw_min_qty", _("Safety Threshold")),
        ("hw_status", _("Stock Status")),
        # Custody & EULA Sign-off Compliance Columns
        ("custody_asset", _("Asset")),
        ("custody_holder", _("Holder")),
        ("custody_status", _("Acceptance Status")),
        ("custody_accepted_date", _("Accepted Date")),
        ("custody_eula_version", _("EULA Version")),
        ("custody_signature_provider", _("Signature Provider")),
        ("custody_qms_reference", _("QMS Reference")),
        ("custody_ip_address", _("IP Address")),
        ("custody_created_date", _("Created Date")),
        ("license_count", _("License Count")),
    ]

    included_columns = forms.MultipleChoiceField(
        choices=COLUMN_CHOICES,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
        required=False,
        label=_("Included Columns"),
        help_text=_(
            "Select the columns to include in your visual report grid. Only columns matching your report type will render."
        ),
    )

    class Meta:
        model = ReportTemplate
        fields = [
            "name",
            "description",
            "report_type",
            "included_columns",
            "include_summary_cards",
            "include_distribution_chart",
            "group_by_field",
            "style_preset",
            "template_content",
            "tenant",
            "filter_tenants",
        ]
        widgets = {
            "template_content": forms.Textarea(attrs={"rows": 15}),
            "tenant": forms.Select(attrs={"class": "form-select"}),
            "filter_tenants": forms.SelectMultiple(attrs={"class": "form-select", "data-tom-select": ""}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = get_current_user()
        if user and not (user.is_superuser or (hasattr(user, "is_staff") and user.is_staff)):
            if "tenant" in self.fields:
                self.fields.pop("tenant")
            if "filter_tenants" in self.fields:
                self.fields.pop("filter_tenants")
        else:
            if "tenant" in self.fields:
                self.fields["tenant"].required = False
                self.fields["tenant"].label = _("Scope / Tenant Filter")
                self.fields["tenant"].empty_label = _("--------- All Tenants ---------")
                self.fields["tenant"].help_text = _(
                    "Select a specific tenant to restrict this report's compiled data strictly to that tenant. "
                    "Choose 'All Tenants' (blank) to aggregate data globally across all tenants."
                )
            if "filter_tenants" in self.fields:
                self.fields["filter_tenants"].label = _("Filter Tenants (Scoping Constellation)")
                self.fields["filter_tenants"].help_text = _(
                    "Select one or more specific tenants to filter this report's compiled data. If none are selected, "
                    "aggregates data globally across all tenants."
                )

    def clean(self):
        cleaned_data = super().clean()
        _resolve_nonadmin_write_tenant(self, get_current_user())
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            instance.tenant = tenant
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class ScheduledReportForm(TenantScopedFormMixin, forms.ModelForm):
    class Meta:
        model = ScheduledReport
        fields = [
            "name",
            "report",
            "recipients",
            "frequency",
            "cron_expression",
            "start_time",
            "format",
            "channels",
            "save_to_archive",
            "is_active",
            "tenant",
            "filter_tenants",
        ]
        widgets = {
            "recipients": forms.Textarea(
                attrs={"rows": 2, "placeholder": "recipient1@example.com, recipient2@example.com"}
            ),
            "tenant": forms.Select(attrs={"class": "form-select"}),
            "report": forms.Select(attrs={"class": "form-select"}),
            "filter_tenants": forms.SelectMultiple(attrs={"class": "form-select", "data-tom-select": ""}),
            "channels": forms.SelectMultiple(attrs={"class": "form-select", "data-tom-select": ""}),
            "cron_expression": forms.TextInput(attrs={"placeholder": "e.g. 0 8 * * 1-5", "class": "form-control"}),
            "start_time": forms.TimeInput(attrs={"type": "time", "class": "form-control"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = get_current_user()
        if user and not (user.is_superuser or (hasattr(user, "is_staff") and user.is_staff)):
            if "tenant" in self.fields:
                self.fields.pop("tenant")
            if "filter_tenants" in self.fields:
                self.fields.pop("filter_tenants")
            # Report/channel choices follow the active canonical read scope
            # (single tenant, tenant group, or All accessible) resolved by the
            # tenant-scoping managers — never an arbitrary AssetHolder profile
            # tenant, which under a multi-tenant scope would hide records the
            # actor can legitimately reach.
            self.fields["report"].queryset = ReportTemplate.objects.for_scope(Scope.current())
            self.fields["channels"].queryset = NotificationChannel.objects.for_scope(Scope.current())
        else:
            if "tenant" in self.fields:
                self.fields["tenant"].required = False
                self.fields["tenant"].label = _("Scope / Tenant Filter")
                self.fields["tenant"].empty_label = _("--------- All Tenants ---------")
                self.fields["tenant"].help_text = _(
                    "Select a specific tenant to restrict this scheduled report's compiled data strictly to that tenant. "
                    "Choose 'All Tenants' (blank) to aggregate data globally across all tenants."
                )
            if "filter_tenants" in self.fields:
                self.fields["filter_tenants"].label = _("Filter Tenants (Scoping Constellation)")
                self.fields["filter_tenants"].help_text = _(
                    "Select one or more specific tenants to filter this scheduled report's compiled data. If none are selected, "
                    "aggregates data globally across all tenants."
                )

        is_admin = bool(user and (user.is_superuser or getattr(user, "is_staff", False)))
        self.helper = FormHelper()
        admin_fieldset_fields = []
        if is_admin:
            admin_fieldset_fields = [
                Row(
                    Column("tenant", css_class="col-md-6"),
                    Column("filter_tenants", css_class="col-md-6"),
                    css_class="row g-3",
                ),
            ]
        layout_fields = [
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-6"),
                    Column("report", css_class="col-md-6"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Schedule"),
                Row(
                    Column("frequency", css_class="col-md-4"),
                    Column("cron_expression", css_class="col-md-4"),
                    Column("start_time", css_class="col-md-4"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Delivery"),
                "recipients",
                "channels",
                Row(
                    Column("format", css_class="col-md-4"),
                    Column("save_to_archive", css_class="col-md-4"),
                    Column("is_active", css_class="col-md-4"),
                    css_class="row g-3",
                ),
            ),
        ]
        if admin_fieldset_fields:
            layout_fields.append(Fieldset(_("Scope"), *admin_fieldset_fields))
        layout_fields += [
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Scheduled Report"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:scheduledreport_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        ]
        self.helper.layout = Layout(*layout_fields)

    def clean(self):
        cleaned_data = super().clean()
        _resolve_nonadmin_write_tenant(self, get_current_user())
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        tenant = _resolve_nonadmin_write_tenant(self, get_current_user())
        if tenant is not None:
            instance.tenant = tenant
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class ReportTemplateFilterForm(FilterForm):
    from extras.filters import ReportTemplateFilterSet

    filterset_class = ReportTemplateFilterSet


class ScheduledReportFilterForm(FilterForm):
    from extras.filters import ScheduledReportFilterSet

    filterset_class = ScheduledReportFilterSet
