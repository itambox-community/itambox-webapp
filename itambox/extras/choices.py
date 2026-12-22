from django.db import models
from django.utils.translation import gettext_lazy as _


class JournalEntryKindChoices(models.TextChoices):
    """Display classification for journal entries (non-persisted extension point)."""

    INFO = "info", _("Information")
    WARNING = "warning", _("Warning")
