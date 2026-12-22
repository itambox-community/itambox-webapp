from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from assets.models import Asset
from core.forms.base import TenantScopedFormMixin
from core.managers import Scope, get_current_tenant
from organization.access import resolved_shared_stock_ids
from organization.models import AssetHolder, Location, TenantResourceGrant


class BaseCheckoutForm(TenantScopedFormMixin, forms.Form):
    assigned_holder = forms.ModelChoiceField(
        queryset=AssetHolder.objects.all().order_by("last_name", "first_name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Assign to Asset Holder"),
    )
    assigned_location = forms.ModelChoiceField(
        queryset=Location.objects.all().select_related("site").order_by("site__name", "name"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Assign to Location"),
    )
    assigned_asset = forms.ModelChoiceField(
        queryset=Asset.objects.all().order_by("asset_tag"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Assign to Asset"),
    )
    notes = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}), label=_("Notes")
    )

    def __init__(self, *args, **kwargs):
        tenant = kwargs.pop("tenant", None)
        item = kwargs.pop("item", None)
        stock_model = kwargs.pop("stock_model", None)
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        # A checkout assigns into the acting tenant, so
        # targets scope to the ACTIVE tenant (falling back to the item's
        # tenant outside a request context — identical for the owner flow,
        # correct for a grantee consuming a shared pool).
        scope_tenant = get_current_tenant() or tenant
        if scope_tenant:
            # Rescope every tenant-owned FK choice. These querysets are
            # import-frozen and unscoped, so without this a checkout could
            # target (and expose in the dropdown) another tenant's holders,
            # locations or assets. Subclasses contribute their own Location
            # source field (source_location / from_location), scoped below.
            # unscoped-objects: explicitly scoped to scope_tenant
            self.fields["assigned_holder"].queryset = AssetHolder.objects.filter(tenant=scope_tenant).order_by(
                "last_name", "first_name"
            )
            # unscoped-objects: explicitly scoped to scope_tenant
            self.fields["assigned_location"].queryset = (
                Location.objects.filter(tenant=scope_tenant).select_related("site").order_by("site__name", "name")
            )
            self.fields["assigned_asset"].queryset = (
                Asset.objects.for_scope(Scope.current()).filter(tenant=scope_tenant).order_by("asset_tag")
            )
            source_q = Q(tenant=scope_tenant)
            shared_location_ids = self._shared_pool_location_ids(item, stock_model, user)
            if shared_location_ids:
                source_q |= Q(pk__in=shared_location_ids)
            for loc_field in ("source_location", "from_location"):
                if loc_field in self.fields:
                    # unscoped: the picker is explicitly bounded by ``source_q`` (active
                    # tenant plus granted pools owned by other tenants); ambient re-scoping
                    # would drop the granted pool's location.
                    self.fields[loc_field].queryset = Location._base_manager.filter(source_q).order_by("name")

    @staticmethod
    def _shared_pool_location_ids(item, stock_model, user):
        """Locations of THIS item's pools shared to the active tenant."""
        if item is None or stock_model is None or item.pk is None:
            return []
        active = get_current_tenant()
        if active is None:
            return []
        item_field = stock_model._meta.model_name.replace("stock", "")
        assignment_names = {
            "accessorystock": "accessoryassignment",
            "componentstock": "componentallocation",
            "consumablestock": "consumableassignment",
        }
        assignment_name = assignment_names.get(stock_model._meta.model_name)
        if assignment_name is None:
            return []
        perm = f"inventory.add_{assignment_name}"
        return list(
            stock_model.objects.filter(
                pk__in=resolved_shared_stock_ids(
                    stock_model,
                    active,
                    user,
                    TenantResourceGrant.ACCESS_USE,
                    perm,
                ),
                **{f"{item_field}_id": item.pk},
            ).values_list("location_id", flat=True)
        )

    def clean(self):
        cleaned_data = super().clean()
        holder = cleaned_data.get("assigned_holder")
        location = cleaned_data.get("assigned_location")
        asset = cleaned_data.get("assigned_asset")

        filled = [t for t in [holder, location, asset] if t is not None]
        if len(filled) == 0:
            raise ValidationError(_("You must select either an Asset Holder, a Location, or an Asset."))
        if len(filled) > 1:
            raise ValidationError(_("Please select exactly one target (either Asset Holder, Location, OR Asset)."))
        return cleaned_data
