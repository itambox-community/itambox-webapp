import logging

from django.contrib.auth.decorators import login_required, permission_required
from django.shortcuts import get_object_or_404, render
from django.urls import reverse, reverse_lazy
from django_tables2 import RequestConfig

from assets.models import Asset
from core.managers import Scope
from itambox.utils import get_paginate_count
from itambox.views.generic import ObjectCloneView, ObjectDeleteView, ObjectDetailView, ObjectEditView, ObjectListView
from organization.models import AssetHolder

from ..forms import CustodyTemplateForm
from ..models import CustodyReceipt, CustodyTemplate
from ..services import (
    scope_custody_receipts,
)
from ..tables import CustodyReceiptTable, CustodyTemplateTable
from .constants import (
    VIEW_CUSTODY_RECEIPT_PERMISSION,
)

logger = logging.getLogger(__name__)


class CustodyTemplateListView(ObjectListView):
    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = CustodyTemplate.objects.select_related("tenant", "tenant_group").prefetch_related("tags")
    table = CustodyTemplateTable
    action_buttons = ("add",)


class CustodyTemplateDetailView(ObjectDetailView):
    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = CustodyTemplate.objects.select_related("tenant", "tenant_group").prefetch_related("tags")
    related_object_exclusions = ("compliance.custodyreceipt",)
    template_name = "compliance/custodytemplates/custodytemplate_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        template = self.get_object()

        can_view_receipts = self.request.user.has_perm(VIEW_CUSTODY_RECEIPT_PERMISSION)
        context["can_view_custody_receipts"] = can_view_receipts
        if can_view_receipts:
            receipts_qs = scope_custody_receipts(
                template.receipts.all().select_related("asset", "holder", "custody_template"),
                user=self.request.user,
                permission=VIEW_CUSTODY_RECEIPT_PERMISSION,
            )
            receipts_table = CustodyReceiptTable(receipts_qs, request=self.request)
            RequestConfig(self.request, paginate={"per_page": get_paginate_count(self.request)}).configure(
                receipts_table
            )
            context["receipts_table"] = receipts_table

        receipt_list_url = reverse("compliance:custodyreceipt_list")
        context["related_objects_list"] = [
            item for item in context.get("related_objects_list", []) if not item["url"].startswith(receipt_list_url)
        ]

        return context


class CustodyTemplateEditView(ObjectEditView):
    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = CustodyTemplate.objects.all()
    model = CustodyTemplate
    model_form = CustodyTemplateForm
    template_name = "generic/object_edit.html"
    default_return_url = "compliance:custodytemplate_list"

    def get_initial(self):
        initial = super().get_initial()
        if "category" in self.request.GET:
            initial["category"] = self.request.GET["category"]
        return initial


class CustodyTemplateCloneView(CustodyTemplateEditView, ObjectCloneView):
    model = CustodyTemplate


class CustodyTemplateDeleteView(ObjectDeleteView):
    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = CustodyTemplate.objects.all()
    model = CustodyTemplate
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("compliance:custodytemplate_list")


@login_required
@permission_required("compliance.view_custodytemplate", raise_exception=True)
def custody_template_preview(request, pk):
    template = get_object_or_404(CustodyTemplate.objects.for_scope(Scope.current()), pk=pk)

    asset = Asset.objects.for_scope(Scope.current()).first()
    if not asset:
        asset = Asset(
            name="[Preview] Professional Corporate Laptop (M3 Max)",
            asset_tag="PREVIEW-LT-099",
            serial_number="PREVIEW-SN-88291-XYZ",
        )

    holder = AssetHolder.objects.for_scope(Scope.current()).first()
    if not holder:
        holder = AssetHolder(first_name="Jane", last_name="Doe", email="jane.doe@organization.com", upn="jane.doe")

    receipt = CustodyReceipt(
        custody_template=template,
        signature_provider=template.signature_provider,
        eula_text=template.eula_text,
        disclaimer=template.disclaimer,
        qms_reference=template.qms_reference,
        acceptance_status=CustodyReceipt.STATUS_PENDING,
    )

    return render(
        request,
        "compliance/custody/sign_portal.html",
        {"asset": asset, "holder": holder, "receipt": receipt, "token": "preview", "is_preview": True},
    )
