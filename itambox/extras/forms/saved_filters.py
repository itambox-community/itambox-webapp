from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Div, Layout, Submit
from django import forms
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.forms import FilterForm, TenantScopedFormMixin
from extras.models import (
    SavedFilter,
)


class SavedFilterForm(TenantScopedFormMixin, forms.ModelForm):
    # ``parameters`` is captured from the list view (the quick-save endpoint), not
    # edited here. ``tenant``/``created_by`` are set by the view, not the user.
    class Meta:
        model = SavedFilter
        fields = ["name", "description", "content_type", "shared", "enabled"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "content_type": forms.Select(attrs={"class": "form-select"}),
            "shared": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = True

        self.fields["content_type"].queryset = ContentType.objects.order_by("app_label", "model")

        button_text = _("Update") if self.instance.pk else _("Create")
        cancel_url = reverse("extras:savedfilter_list")

        self.helper.layout = Layout(
            "name",
            "description",
            "content_type",
            Div("shared", css_class="mb-3 form-check"),
            Div("enabled", css_class="mb-3 form-check"),
            HTML('<div class="mt-3">'),
            Submit("submit", button_text, css_class="btn btn-primary"),
            HTML('<a href="{}" class="btn btn-outline-secondary ms-2">{}</a>'.format(cancel_url, _("Cancel"))),
            HTML("</div>"),
        )


class SavedFilterFilterForm(FilterForm):
    from extras.filters import SavedFilterFilterSet

    filterset_class = SavedFilterFilterSet
