from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class Dashboard(models.Model):
    # Dashboards are personal user objects — they are NOT tenant-scoped rows.
    # The `tenant` field only narrows widget data; it does not gate access to
    # the dashboard itself.  Using the plain manager ensures that
    # filter_by_tenant()'s fail-close (→ .none() when no tenant context) does
    # not prevent users from seeing their own dashboards.
    objects = models.Manager()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="dashboards", verbose_name=_("User")
    )
    name = models.CharField(max_length=100, default="Main Dashboard", verbose_name=_("Name"))
    is_default = models.BooleanField(default=False, verbose_name=_("Is Default"))
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="dashboards",
        verbose_name=_("Tenant"),
        help_text=_("Scope all widgets on this dashboard to this specific tenant context."),
    )
    layout = models.JSONField(
        default=list, blank=True, verbose_name=_("Layout"), help_text=_("Ordered list of widget config dicts")
    )
    created = models.DateTimeField(auto_now_add=True)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name"]
        verbose_name = _("Dashboard")
        verbose_name_plural = _("Dashboards")

    def __str__(self):
        if self.tenant:
            return f"{self.name} ({self.tenant.name}) for {self.user.username}"
        return f"{self.name} for {self.user.username}"

    def add_widget(self, widget_class, title=None, **config):
        """Add a new widget to the end of the layout."""
        entry = {
            "widget": widget_class,
            "title": title,
            "visible": True,
            "w": 4,
            "h": 2,
            "config": {},
            **config,
        }
        self.layout.append(entry)
        self.save(update_fields=["layout"])

    def remove_widget(self, index):
        """Remove a widget by its index in the layout list."""
        if 0 <= index < len(self.layout):
            self.layout.pop(index)
            self.save(update_fields=["layout"])

    def update_widget(self, index, **kwargs):
        """Update widget config at the given index."""
        if 0 <= index < len(self.layout):
            self.layout[index].update(kwargs)
            self.layout = list(self.layout)
            self.save(update_fields=["layout"])

    def move_widget(self, from_index, to_index):
        """Reorder a widget within the layout."""
        layout = self.layout
        if 0 <= from_index < len(layout) and 0 <= to_index < len(layout):
            widget = layout.pop(from_index)
            layout.insert(to_index, widget)
            self.save(update_fields=["layout"])
