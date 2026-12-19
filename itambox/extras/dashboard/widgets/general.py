import re
from html import unescape

import markdown as md
from django import forms
from django.db.models import Q
from django.urls import reverse
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from assets.models import Asset, AssetType, Manufacturer, StatusLabel
from core.models import ObjectChange
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import get_scoped_queryset, internal_change_noise_q
from extras.models import Bookmark
from extras.utils import resolve_generic_items
from inventory.models import (
    Accessory,
    Component,
    Consumable,
)
from licenses.models import License
from organization.models import Location, Site, Tenant
from software.models import Software
from subscriptions.models import Subscription


class NoteWidget(DashboardWidget):
    widget_id = "note"
    icon = "note-text-outline"
    title = _lazy("Note")
    description = _lazy("Display arbitrary custom content. Markdown is supported.")
    template_name = "extras/dashboard/widgets/note.html"

    class ConfigForm(WidgetConfigForm):
        content = forms.CharField(
            label=_("Content"),
            widget=forms.Textarea(attrs={"class": "form-control", "rows": 6}),
            required=False,
            help_text=_("Markdown is supported (headings, bold, lists, links, tables, code)."),
        )

    def get_context(self, request):
        raw = self.get_config_value("content", "")
        content_html = ""
        if raw:
            # Escape FIRST so user-supplied raw HTML/scripts are neutralized,
            # then let markdown add formatting on top of the escaped text.
            # (Tradeoff: the blockquote '>' prefix is escaped away — acceptable
            # in exchange for XSS safety without a sanitizer dependency.)
            #
            # The extension list is spelled out instead of using the "extra"
            # bundle: "extra" pulls in attr_list, which turns `{: onmouseover=… }`
            # into a real attribute on the preceding element. Escaping the text
            # is not enough there, because attr_list reads the braces after
            # unescaping. Keep the remaining "extra" members explicitly so the
            # formatting surface does not change; a dashboard is per-user today,
            # but shared dashboards would make that stored XSS.
            rendered = md.markdown(
                escape(raw),
                extensions=[
                    "abbr",
                    "def_list",
                    "fenced_code",
                    "footnotes",
                    "md_in_html",
                    "tables",
                    "sane_lists",
                    "nl2br",
                ],
            )

            # escape() does not touch markdown link syntax, so [x](javascript:…)/[y](data:…)
            # still emit a dangerous href/src. Neutralize those schemes to '#'.
            #
            # Bypass hardening: browsers strip ASCII control characters (tabs,
            # newlines, \x00-\x1f) from inside a URL scheme before evaluating
            # it, so "java\tscript:" is treated as "javascript:" by the browser
            # even though the raw pattern match would miss it. Additionally,
            # HTML entities (e.g. &#106;avascript:) can encode scheme chars.
            # Mitigation: decode HTML entities and strip ASCII control characters
            # from each URL value before scheme-checking, then re-block on the
            # normalised form.
            def _neutralize_url(m):
                attr_prefix = m.group(1)  # e.g. 'href="'
                url_value = m.group(2)  # everything up to the closing '"'
                # 1. Decode HTML entities that may encode scheme characters.
                decoded = unescape(url_value)
                # 2. Strip ASCII control characters (\x00–\x1f) from the URL
                #    so "java\x09script:" normalises to "javascript:".
                stripped = re.sub(r"[\x00-\x1f]", "", decoded)
                # 3. Check the normalised scheme against the blocklist.
                if re.match(r"\s*(?:javascript|data|vbscript)\s*:", stripped, re.IGNORECASE):
                    return attr_prefix + '#"'
                return m.group(0)

            rendered = re.sub(
                r'((?:href|src)\s*=\s*")([^"]*)"',
                _neutralize_url,
                rendered,
                flags=re.IGNORECASE,
            )
            content_html = mark_safe(rendered)
        return {
            "content": raw,
            "content_html": content_html,
        }


OBJECT_COUNT_MODEL_CHOICES = [
    ("assets.asset", _lazy("Assets")),
    ("assets.assettype", _lazy("Asset Types")),
    ("assets.manufacturer", _lazy("Manufacturers")),
    ("assets.statuslabel", _lazy("Status Labels")),
    ("inventory.component", _lazy("Components")),
    ("inventory.accessory", _lazy("Accessories")),
    ("inventory.consumable", _lazy("Consumables")),
    ("organization.site", _lazy("Sites")),
    ("organization.tenant", _lazy("Tenants")),
    ("organization.location", _lazy("Locations")),
    ("licenses.license", _lazy("Licenses")),
    ("subscriptions.subscription", _lazy("Subscriptions")),
    ("software.software", _lazy("Software")),
]


class ObjectCountsWidget(DashboardWidget):
    widget_id = "object-counts"
    required_target_permissions = ()
    icon = "counter"
    title = _lazy("Object Counts")
    description = _lazy("Display counts of object types with links to their list views.")
    template_name = "extras/dashboard/widgets/object_counts.html"

    class ConfigForm(WidgetConfigForm):
        # NOTE: the former 'display_style' option was dropped — the widget now
        # always renders the quiet label/number row list. Stale values in
        # saved configs are simply ignored.
        models = forms.MultipleChoiceField(
            label=_("Models"),
            choices=OBJECT_COUNT_MODEL_CHOICES,
            widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
            required=False,
        )

    def get_required_target_permissions(self):
        selected = self.get_config_value("models", [])
        return tuple(
            f"{app_label}.view_{model_name}"
            for app_label, model_name in (key.split(".", 1) for key in selected if "." in key)
        )

    def _get_model_label(self, key):
        for k, label in OBJECT_COUNT_MODEL_CHOICES:
            if k == key:
                return label
        return key

    def get_context(self, request):
        selected = self.get_config_value("models", [])
        if not selected:
            return {"counts": [], "has_data": False}

        model_map = {
            "assets.asset": (Asset, "assets:asset_list"),
            "assets.assettype": (AssetType, "assets:assettype_list"),
            "assets.manufacturer": (Manufacturer, "assets:manufacturer_list"),
            "assets.statuslabel": (StatusLabel, "assets:statuslabel_list"),
            "inventory.component": (Component, "inventory:component_list"),
            "inventory.accessory": (Accessory, "inventory:accessory_list"),
            "inventory.consumable": (Consumable, "inventory:consumable_list"),
            "organization.site": (Site, "organization:site_list"),
            "organization.tenant": (Tenant, "organization:tenant_list"),
            "organization.location": (Location, "organization:location_list"),
            "licenses.license": (License, "licenses:license_list"),
            "subscriptions.subscription": (Subscription, "subscriptions:subscription_list"),
            "software.software": (Software, "software:software_list"),
        }
        counts = []
        for key in selected:
            info = model_map.get(key)
            if info is None:
                continue
            model_cls, url_name = info
            try:
                scoped_qs = get_scoped_queryset(model_cls, request, config=self.config.get("config", {}))
                count = scoped_qs.count()
                label = self._get_model_label(key)
                url = reverse(url_name)
                counts.append({"label": label, "count": count, "url": url})
            # broad except: render-degrade: one unreadable model shows "?" instead of failing the widget
            except Exception:
                counts.append({"label": self._get_model_label(key), "count": "?", "url": None})
        return {
            "counts": counts,
            "has_data": True,
        }


class ChangelogWidget(DashboardWidget):
    widget_id = "recent-activity"
    required_target_permissions = ("core.view_objectchange",)
    icon = "history"
    title = _lazy("Change Log")
    description = _lazy("Recent object changes across the system (create, update, delete)")
    template_name = "extras/dashboard/widgets/activity.html"

    class ConfigForm(WidgetConfigForm):
        limit = forms.IntegerField(
            label=_("Max Items to Display"),
            initial=10,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )
        action_filter = forms.ChoiceField(
            label=_("Filter by Action"),
            choices=[
                ("", _lazy("All Actions")),
                ("create", _lazy("Creations Only")),
                ("update", _lazy("Updates Only")),
                ("delete", _lazy("Deletions Only")),
            ],
            initial="",
            widget=forms.Select(attrs={"class": "form-select"}),
            required=False,
        )
        models = forms.MultipleChoiceField(
            label=_("Filter by Object Types"),
            choices=OBJECT_COUNT_MODEL_CHOICES,
            widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
            required=False,
            help_text=_("If none selected, changes for all object types will be shown."),
        )
        hide_event_noise = forms.BooleanField(
            label=_("Hide Internal Event Entries"),
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
            help_text=_("Hide system-generated entries and background job updates so the feed shows human activity."),
        )

    def get_context(self, request):

        limit = self.get_config_value("limit", 10)
        action = self.get_config_value("action_filter", "")
        selected_models = self.get_config_value("models", [])

        qs = get_scoped_queryset(ObjectChange, request, config=self.config.get("config", {}))

        if self.get_config_value("hide_event_noise", True):
            qs = qs.exclude(internal_change_noise_q())

        if action:
            qs = qs.filter(action=action)

        if selected_models:
            ct_filters = Q()
            for m_label in selected_models:
                try:
                    app_label, model_name = m_label.split(".")
                    ct_filters |= Q(changed_object_type__app_label=app_label, changed_object_type__model=model_name)
                except ValueError:
                    continue
            qs = qs.filter(ct_filters)

        changes = qs.select_related("user", "changed_object_type").prefetch_related("changed_object")[:limit]

        return {
            "recent_changes": changes,
            "action_filter": action,
            "limit": limit,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("objectchange_list"), "label": _("View Full Change Log")}]


class BookmarksWidget(DashboardWidget):
    widget_id = "my-bookmarks"
    icon = "star-outline"
    title = _lazy("My Bookmarks")
    description = _lazy("Quick-access list of objects you have starred (personal, per-user)")
    template_name = "extras/dashboard/widgets/bookmarks.html"

    class ConfigForm(WidgetConfigForm):
        limit = forms.IntegerField(
            label=_("Max Items to Display"),
            initial=10,
            min_value=1,
            max_value=50,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )

    def get_context(self, request):

        limit = self.get_config_value("limit") or 10
        rows = list(Bookmark.objects.filter(user=request.user).select_related("model")[:limit])
        return {"bookmarked_items": resolve_generic_items(rows)}

    def get_footer_links(self, request):

        return [{"url": reverse("users:user_bookmarks"), "label": _("All Bookmarks")}]
