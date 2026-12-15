from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Column, Fieldset, Layout, Row, Submit
from django import forms
from django.utils.translation import gettext_lazy as _

from core.forms import TenantScopedFormMixin
from extras.models import (
    ExportTemplate,
    LabelTemplate,
)
from itambox.labels import label_registry

from ._helpers import exportable_content_types, labelled_content_types


class LabelTemplateForm(TenantScopedFormMixin, forms.ModelForm):
    """Author a global LabelTemplate (superuser-only; see LabelTemplateEditView).

    ``content_types`` is limited to labelled models. QR codes carry the
    object's reference and suit every labelled model; the linear formats
    encode a short identifier and are refused for models without one.
    """

    class Meta:
        model = LabelTemplate
        fields = [
            "name",
            "description",
            "content_types",
            "page_width",
            "page_height",
            "barcode_format",
            "template_code",
        ]
        widgets = {
            "template_code": forms.Textarea(attrs={"rows": 10}),
            "content_types": forms.SelectMultiple(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["content_types"].queryset = labelled_content_types()
        self.fields["content_types"].required = True
        self.helper = FormHelper()
        self.helper.layout = Layout(
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-8"),
                    Column("barcode_format", css_class="col-md-4"),
                    css_class="row g-3",
                ),
                "content_types",
                "description",
            ),
            Fieldset(
                _("Page Size"),
                Row(
                    Column("page_width", css_class="col-md-6"),
                    Column("page_height", css_class="col-md-6"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Template"),
                "template_code",
            ),
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Label Template"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:labeltemplate_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        )

    def clean(self):
        cleaned = super().clean()
        barcode_format = cleaned.get("barcode_format")
        if barcode_format in LabelTemplate.LINEAR_FORMATS:
            unsupported = [
                str(content_type.model_class()._meta.verbose_name_plural)
                for content_type in cleaned.get("content_types") or ()
                if not label_registry.get(content_type.model_class()).supports_linear_barcodes
            ]
            if unsupported:
                self.add_error(
                    "barcode_format",
                    _("%(types)s labels support QR codes only.") % {"types": ", ".join(unsupported)},
                )
        return cleaned


class ExportTemplateForm(TenantScopedFormMixin, forms.ModelForm):
    """Author a global ExportTemplate (superuser-only; see ExportTemplateEditView).

    Curates ``content_type`` to exportable domain models and validates that
    ``template_code`` actually compiles in the sandbox used at render time, so a
    broken template is rejected here rather than 500-ing a member's export later.
    """

    class Meta:
        model = ExportTemplate
        fields = [
            "name",
            "content_type",
            "description",
            "template_code",
            "mime_type",
            "file_extension",
            "as_attachment",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "template_code": forms.Textarea(
                attrs={
                    "rows": 16,
                    "class": "font-monospace",
                    "spellcheck": "false",
                    "data-no-dirty-track": "false",
                }
            ),
        }
        help_texts = {
            "template_code": _(
                "Jinja2 template rendered once over the whole result set. The full "
                "queryset is available as <code>queryset</code>. Loop over it with "
                "<code>{% for obj in queryset %}…{% endfor %}</code> and emit your own "
                "header row. Built-in filters such as <code>|tojson</code> are available."
            ),
            "mime_type": _("Sent as the Content-Type header, e.g. text/csv or application/json."),
            "file_extension": _("Appended to the download filename (without a leading dot)."),
            "as_attachment": _(
                "Download the result as a file. Disable to render inline in the browser (useful for previewing)."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["content_type"].queryset = exportable_content_types()
        self.fields["content_type"].label = _("Model")
        self.fields["content_type"].help_text = _("The object type this template can export.")
        self.fields["file_extension"].required = False

        self.helper = FormHelper()
        self.helper.layout = Layout(
            Fieldset(
                _("Identity"),
                Row(
                    Column("name", css_class="col-md-7"),
                    Column("content_type", css_class="col-md-5"),
                    css_class="row g-3",
                ),
                "description",
            ),
            Fieldset(
                _("Output"),
                Row(
                    Column("mime_type", css_class="col-md-6"),
                    Column("file_extension", css_class="col-md-3"),
                    Column("as_attachment", css_class="col-md-3 d-flex align-items-end"),
                    css_class="row g-3",
                ),
            ),
            Fieldset(
                _("Template"),
                "template_code",
            ),
            HTML('<div class="mt-4"></div>'),
            Submit("submit", _("Save Export Template"), css_class="btn btn-primary"),
            HTML(
                '<a href="{% url \'extras:exporttemplate_list\' %}" class="btn btn-outline-secondary ms-2" '
                'data-no-dirty-track="true">' + str(_("Cancel")) + "</a>"
            ),
        )

    def clean_file_extension(self):
        # Normalise: drop a leading dot and lowercase so filenames stay tidy.
        ext = (self.cleaned_data.get("file_extension") or "").strip().lstrip(".").lower()
        return ext

    def clean_template_code(self):
        code = self.cleaned_data.get("template_code") or ""
        # inline import: heavy-import: jinja2 is only needed when validating template authoring,
        # not on every forms.py import.
        from jinja2 import TemplateSyntaxError

        try:
            ExportTemplate.get_jinja_environment().from_string(code)
        except TemplateSyntaxError as exc:
            raise forms.ValidationError(
                _("Template syntax error on line %(line)s: %(message)s")
                % {
                    "line": exc.lineno,
                    "message": exc.message,
                }
            ) from exc
        return code
