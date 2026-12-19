import logging

from django.urls import reverse_lazy

from itambox.views.generic import ObjectDeleteView, ObjectDetailView, ObjectEditView, ObjectListView

from ..filters import SignatureProviderConfigFilterSet
from ..forms import SignatureProviderConfigForm
from ..forms_filter import SignatureProviderConfigFilterForm
from ..models import SignatureProviderConfig
from ..registry import signature_providers
from ..services import (
    provider_settings_for,
)
from ..tables import SignatureProviderConfigTable

logger = logging.getLogger(__name__)


class _ProviderConfigQuerysetMixin:
    """Install-wide configs are visible to everyone in scope but writable only by platform admins."""

    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = SignatureProviderConfig.objects.select_related("tenant")

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, "writes", False) and not self.request.user.is_superuser:
            queryset = queryset.filter(tenant__isnull=False)
        return queryset


class SignatureProviderConfigListView(ObjectListView):
    # unscoped-objects: generic view scopes its own queryset; the class attribute is only the base queryset
    queryset = SignatureProviderConfig.objects.select_related("tenant")
    table = SignatureProviderConfigTable
    filterset = SignatureProviderConfigFilterSet
    filterset_form = SignatureProviderConfigFilterForm
    action_buttons = ("add",)


class SignatureProviderConfigDetailView(_ProviderConfigQuerysetMixin, ObjectDetailView):
    template_name = "compliance/signatureproviderconfigs/signatureproviderconfig_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        config = self.object
        provider = signature_providers.get(config.provider)
        context["provider_label"] = provider.verbose_name if provider is not None else config.provider
        context["provider_registered"] = provider is not None
        context["secret_keys"] = config.secret_keys
        context["callback_url"] = provider_settings_for(config, request=self.request).callback_url
        return context


class SignatureProviderConfigEditView(_ProviderConfigQuerysetMixin, ObjectEditView):
    writes = True
    model = SignatureProviderConfig
    model_form = SignatureProviderConfigForm
    template_name = "generic/object_edit.html"
    default_return_url = "compliance:signatureproviderconfig_list"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class SignatureProviderConfigDeleteView(_ProviderConfigQuerysetMixin, ObjectDeleteView):
    writes = True
    model = SignatureProviderConfig
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("compliance:signatureproviderconfig_list")
