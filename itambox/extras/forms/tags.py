from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Layout, Submit
from django import forms
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.forms import ColorFieldFormMixin, FilterForm, TenantScopedFormMixin
from extras.filters import TagFilter
from extras.models import (
    Tag,
)


class TagForm(TenantScopedFormMixin, ColorFieldFormMixin, forms.ModelForm):
    # color is handled by ColorFieldFormMixin (prepends '#' on init, strips on clean)
    color = forms.CharField(
        max_length=7,
        required=False,
        widget=forms.TextInput(attrs={"type": "color", "class": "form-control form-control-color"}),
    )

    class Meta:
        model = Tag
        fields = ["name", "slug", "color", "description"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "slug": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.TextInput(attrs={"class": "form-control"}),
        }
        help_texts = {
            "slug": _("URL-friendly identifier."),
            "color": _("Hexadecimal color code (e.g., 00ff00 for green)."),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = True
        button_text = _("Update") if self.instance.pk else _("Create")
        cancel_url = reverse("extras:tag_list")
        self.helper.layout = Layout(
            "name",
            "slug",
            "color",
            "description",
            HTML('<div class="mt-3">'),
            Submit("submit", button_text, css_class="btn btn-primary"),
            HTML('<a href="{}" class="btn btn-outline-secondary ms-2">{}</a>'.format(cancel_url, _("Cancel"))),
            HTML("</div>"),
        )


# --- Tag Filter Form ---
class TagFilterForm(FilterForm):
    filterset_class = TagFilter
