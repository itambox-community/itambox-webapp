from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.csv_utils import csv_safe, safe_csv_filename
from core.models import BaseModel, ChangeLoggingMixin
from core.sandbox import hardened_sandbox_environment


class ExportTemplate(ChangeLoggingMixin, BaseModel):
    changelog_global = True  # global template → changelog attributed to tenant=None
    # Server-side Jinja2 template (an SSTI surface) — audit changes to it, to
    # match its siblings LabelTemplate / ReportTemplate which already log.
    # Fallback Content-Type when ``mime_type`` is left blank (NetBox parity).
    DEFAULT_MIME_TYPE = "text/plain; charset=utf-8"

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="export_templates", verbose_name=_("Content Type")
    )
    template_code = models.TextField(
        verbose_name=_("Template Code"),
        help_text=_("Jinja2 template rendered once over the whole result set, which is available as `queryset`."),
    )
    mime_type = models.CharField(
        max_length=50,
        default="text/csv",
        blank=True,
        verbose_name=_("MIME Type"),
        help_text=_("MIME type for the exported file"),
    )
    file_extension = models.CharField(max_length=10, default="csv", blank=True, verbose_name=_("File Extension"))
    as_attachment = models.BooleanField(
        default=True,
        verbose_name=_("Download as attachment"),
        help_text=_("Serve the rendered output as a file download. Disable to display it inline in the browser."),
    )

    class Meta:
        ordering = ["content_type", "name"]
        verbose_name = _("Export Template")
        verbose_name_plural = _("Export Templates")
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "name"], name="core_exporttemplate_unique_content_type_name"
            )
        ]

    def __str__(self):
        return f"{self.content_type.model} - {self.name}"

    def get_absolute_url(self):
        return reverse("extras:exporttemplate_detail", kwargs={"pk": self.pk})

    @staticmethod
    def get_jinja_environment(autoescape=False):
        """A hardened sandboxed Jinja2 environment for rendering export templates.

        Built on ``ImmutableSandboxedEnvironment`` (blocks dunder access + builtin
        mutation gadgets), with the documented SSTI sandbox-escape primitives
        (``|attr``, ``|format``, ``|format_map``, ``|map``, ``|pprint``, ``|xmlattr``)
        and gadget globals (``cycler``/``joiner``/``namespace``/``lipsum``) removed.
        Authoring is already restricted to superusers, so this is defence-in-depth.

        We deliberately never expose Jinja ``Environment`` parameters (``finalize``,
        ``undefined``, …) to stored template data — that is the CVE-2026-29514 RCE
        vector in NetBox's analogous ExportTemplate.
        """
        env = hardened_sandbox_environment(autoescape=autoescape)
        # Useful, safe export helper: neutralise spreadsheet formula injection.
        env.filters["csv_safe"] = csv_safe
        return env

    def _autoescape_for_output(self):
        # Escape interpolated {{ ... }} only for markup output (HTML/XHTML/SVG/XML),
        # where unescaped tenant data would be stored XSS or break the document. CSV/
        # JSON/plain text MUST stay un-escaped, or the rendered document is corrupted.
        mime = (self.mime_type or "").lower()
        return "html" in mime or "svg" in mime or "xml" in mime

    def render(self, queryset):
        """Render the entire queryset in a single pass (NetBox-style).

        The template author iterates the rows themselves via ``queryset`` and emits
        any header. Returns the rendered string with CRLF normalised to LF.
        """
        env = self.get_jinja_environment(autoescape=self._autoescape_for_output())
        template = env.from_string(self.template_code)
        output = template.render(queryset=queryset)
        return output.replace("\r\n", "\n")

    def get_export_filename(self, model):
        """ASCII-safe download filename for this template applied to ``model``."""
        ext = f".{self.file_extension}" if self.file_extension else ""
        return safe_csv_filename(f"{model._meta.model_name}_export{ext}", default=f"export{ext}")


class LabelTemplate(ChangeLoggingMixin, BaseModel):
    changelog_global = True  # global template → changelog attributed to tenant=None

    FORMAT_QR = "qr"
    FORMAT_CODE128 = "code128"
    FORMAT_CODE39 = "code39"
    # QR carries the object's globally unique reference and works for every
    # labelled model. The linear formats cannot hold a URL and encode the
    # model's short identifier instead, so they apply only to models whose
    # label registration provides one (itambox.labels.LabelSpec.barcode_value).
    LINEAR_FORMATS = frozenset({FORMAT_CODE128, FORMAT_CODE39})
    BARCODE_FORMAT_CHOICES = [
        (FORMAT_QR, _("QR Code")),
        (FORMAT_CODE128, _("Code 128")),
        (FORMAT_CODE39, _("Code 39")),
    ]

    name = models.CharField(max_length=255, unique=True, verbose_name=_("Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    content_types = models.ManyToManyField(
        ContentType,
        related_name="+",
        blank=True,
        verbose_name=_("Object Types"),
        help_text=_("The kinds of objects this template prints labels for."),
    )
    page_width = models.FloatField(default=2.25, verbose_name=_("Page Width"), help_text=_("Label width in inches"))
    page_height = models.FloatField(default=1.25, verbose_name=_("Page Height"), help_text=_("Label height in inches"))
    barcode_format = models.CharField(
        max_length=20,
        default=FORMAT_QR,
        verbose_name=_("Barcode Format"),
        choices=BARCODE_FORMAT_CHOICES,
    )
    template_code = models.TextField(
        blank=True, verbose_name=_("Template Code"), help_text=_("Jinja2/HTML template for label layout")
    )

    class Meta:
        ordering = ["name"]
        verbose_name = _("Label Template")
        verbose_name_plural = _("Label Templates")

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("extras:labeltemplate_detail", kwargs={"pk": self.pk})

    @property
    def uses_linear_barcode(self) -> bool:
        return self.barcode_format in self.LINEAR_FORMATS

    @classmethod
    def for_model(cls, model):
        """Saved templates that print labels for ``model``."""
        return cls.objects.filter(content_types=ContentType.objects.get_for_model(model))
