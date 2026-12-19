# This file is adapted from NetBox (https://github.com/netbox-community/netbox).
# Copyright (c) DigitalOcean, LLC.
# Licensed under the Apache License, Version 2.0.

import ipaddress
import logging

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Column, Layout, Row
from django import forms
from django.conf import settings  # Import settings
from django.contrib.auth import get_user_model
from django.utils import translation
from django.utils.translation import gettext_lazy as _

from core.forms import TenantScopedFormMixin

# Import UserPreference from this app's models
from ..models import UserPreference
from ..services import DEFAULT_WORKSPACE_KEY, workspace_choices

logger = logging.getLogger(__name__)
User = get_user_model()


class UserProfileForm(TenantScopedFormMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ["first_name", "last_name", "email"]


class UserPreferencesForm(TenantScopedFormMixin, forms.Form):
    # Define fields explicitly
    pagination_per_page = forms.ChoiceField(
        choices=settings.PAGINATE_COUNT_CHOICES,
        label=_("Items Per Page"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    theme = forms.ChoiceField(
        choices=UserPreference.THEME_CHOICES,  # Reference choices from model
        required=False,
        label=_("Theme"),
        help_text=_(
            "Automatic follows the light or dark setting of your operating system and updates when it changes."
        ),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    language = forms.ChoiceField(
        choices=settings.LANGUAGES,
        required=False,
        label=_("Language"),
        help_text=_("Interface language. Applies across the whole application."),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    default_workspace = forms.ChoiceField(
        choices=(),
        required=False,
        label=_("Default workspace"),
        help_text=_("Workspace selected automatically when you sign in. You can still switch workspaces at any time."),
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, user, *args, **kwargs):
        """Load initial data from UserPreference."""
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["default_workspace"].choices = workspace_choices(self.user)
        self.fields["default_workspace"].initial = ""
        self._load_initial_preferences()
        self.fields["language"].initial = self._initial_language()

    def _load_initial_preferences(self):
        try:
            # Use filter().first() to avoid DoesNotExist exception
            prefs = UserPreference.objects.filter(user=self.user).first()
            if prefs and prefs.data:
                pagination_prefs = prefs.data.get("pagination", {})
                theme_prefs = prefs.data.get("theme", {})

                initial_per_page = pagination_prefs.get("per_page", settings.DEFAULT_PAGINATE_COUNT)
                # New accounts and rows without a theme follow the operating system
                initial_theme = theme_prefs.get("theme", UserPreference.DEFAULT_THEME)

                # Ensure initial value is valid before setting
                if initial_per_page in dict(settings.PAGINATE_COUNT_CHOICES):
                    self.fields["pagination_per_page"].initial = initial_per_page
                else:
                    # Fallback if stored pref is invalid
                    self.fields["pagination_per_page"].initial = settings.DEFAULT_PAGINATE_COUNT

                if initial_theme in dict(UserPreference.THEME_CHOICES):
                    self.fields["theme"].initial = initial_theme
                else:
                    # Fallback if stored pref is invalid
                    self.fields["theme"].initial = UserPreference.DEFAULT_THEME

                initial_workspace = prefs.data.get(DEFAULT_WORKSPACE_KEY, "")
                valid_workspaces = {value for value, _label in self.fields["default_workspace"].choices}
                self.fields["default_workspace"].initial = (
                    initial_workspace if initial_workspace in valid_workspaces else ""
                )

            else:
                # Set defaults if no preferences exist
                self.fields["pagination_per_page"].initial = settings.DEFAULT_PAGINATE_COUNT
                self.fields["theme"].initial = UserPreference.DEFAULT_THEME

        except Exception:
            # broad except: render-degrade: the page must render with default preferences when the stored value cannot be read
            # Fallback to defaults on any error loading preferences
            self.fields["pagination_per_page"].initial = settings.DEFAULT_PAGINATE_COUNT
            self.fields["theme"].initial = UserPreference.DEFAULT_THEME

    def _initial_language(self):
        # Language initial: stored preference first, else the active language
        valid_languages = dict(settings.LANGUAGES)
        stored_language = None
        try:
            prefs = UserPreference.objects.filter(user=self.user).first()
            if prefs and prefs.data:
                stored_language = prefs.data.get("language")
        # broad except: render-degrade: an unreadable stored language falls back to the active one
        except Exception:
            stored_language = None
        if stored_language not in valid_languages:
            stored_language = translation.get_language()
        if stored_language not in valid_languages:
            stored_language = settings.LANGUAGE_CODE
        return stored_language

    def save(self):
        """Save form data to UserPreference."""
        prefs, created_at = UserPreference.objects.get_or_create(user=self.user)

        # Ensure prefs.data is initialized as a dict if it's None or not set
        if prefs.data is None:
            prefs.data = {}

        # Update pagination preferences
        if "pagination" not in prefs.data:
            prefs.data["pagination"] = {}
        prefs.data["pagination"]["per_page"] = self.cleaned_data["pagination_per_page"]

        # Update theme preferences
        if "theme" not in prefs.data:
            prefs.data["theme"] = {}
        stored_theme = self.cleaned_data.get("theme")
        prefs.data["theme"]["theme"] = (
            stored_theme if stored_theme in dict(UserPreference.THEME_CHOICES) else UserPreference.DEFAULT_THEME
        )

        # Update language preference (the active cookie is set by the view)
        language = self.cleaned_data.get("language")
        if language and language in dict(settings.LANGUAGES):
            prefs.data["language"] = language

        default_workspace = self.cleaned_data.get("default_workspace", "")
        if default_workspace:
            prefs.data[DEFAULT_WORKSPACE_KEY] = default_workspace
        else:
            prefs.data.pop(DEFAULT_WORKSPACE_KEY, None)

        prefs.save()


class TableConfigForm(forms.Form):
    """
    Form for configuring table columns.
    Adapted from NetBox pattern.
    """

    available_columns = forms.MultipleChoiceField(
        choices=[],
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 10, "class": "form-select available-columns"}),
        label=_("Available Columns"),
    )
    columns = forms.MultipleChoiceField(
        choices=[],
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 10, "class": "form-select selected-columns"}),
        label=_("Selected Columns"),
    )

    def __init__(self, table, *args, **kwargs):
        self.table = table
        user_config = kwargs.pop("user_config", {})  # e.g., {'columns': [...], 'ordering': [...]} or {}
        super().__init__(*args, **kwargs)

        logger.debug("TableConfigForm received user_config: %s", user_config)

        # Determine initial selected columns (priority: user > table default > all)
        default_cols = getattr(table.Meta, "default_columns", None)
        initial_selected_names = user_config.get("columns", default_cols)
        # Treat empty list (from Reset) the same as None — fall back to defaults
        if not initial_selected_names:
            # Fallback if no user pref and no Meta.default_columns
            # Use Meta.fields or all non-excluded fields
            if hasattr(table.Meta, "fields"):
                initial_selected_names = list(table.Meta.fields)
            else:
                exclude = getattr(table.Meta, "exclude", ("pk", "actions"))
                initial_selected_names = [name for name in table.base_columns.keys() if name not in exclude]

        logger.debug("TableConfigForm initial selected names: %s", initial_selected_names)

        # Populate choices based on the table definition
        all_column_choices = {
            name: str(column.verbose_name)
            for name, column in table.columns.items()
            if name
            not in getattr(table.Meta, "exclude_from_config", ("pk", "actions"))  # Allow explicit exclusion from config
        }

        available_choices = []
        selected_choices = []

        # Populate selected_choices based on initial_selected_names order
        for name in initial_selected_names:
            if name in all_column_choices:
                selected_choices.append((name, all_column_choices[name]))

        # Populate available_choices with remaining columns, sorted by verbose name
        selected_names_set = set(initial_selected_names)
        available_choices = sorted(
            [(name, verbose) for name, verbose in all_column_choices.items() if name not in selected_names_set],
            key=lambda item: item[1],  # Sort by verbose name
        )

        # Assign choices to the form fields
        self.fields["available_columns"].choices = available_choices
        self.fields["columns"].choices = selected_choices

        logger.debug("TableConfigForm final available choices: %s", available_choices)
        logger.debug("TableConfigForm final selected choices: %s", selected_choices)

    @property
    def table_name(self):
        if not self.table:
            return None
        app_label = self.table.Meta.model._meta.app_label
        model_name = self.table.Meta.model._meta.model_name
        return f"{app_label}.{model_name}"


class TokenForm(TenantScopedFormMixin, forms.ModelForm):
    expires = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        help_text=_("Optional expiration date. Leave blank for a token that never expires."),
    )
    allowed_ips = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": _("e.g., 192.168.1.0/24, 10.0.0.5")}),
        help_text=_(
            "Comma-separated IPs or CIDR prefixes allowed to use this token. Leave blank to allow any address."
        ),
    )

    class Meta:
        from ..models import Token

        model = Token
        fields = ["description", "write_enabled", "allowed_ips", "expires"]
        widgets = {
            "description": forms.TextInput(
                attrs={"class": "form-control", "placeholder": _("e.g., Personal Laptop API Access")}
            ),
            "write_enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # form_tag=False because the surrounding template already provides <form> and the
        # CSRF token; setting it here prevents a nested <form> element being rendered.
        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Row(
                Column("write_enabled", css_class="col-md-6"),
                Column("expires", css_class="col-md-6"),
                css_class="row g-3",
            ),
            "description",
            "allowed_ips",
        )

    def clean_allowed_ips(self):
        raw = self.cleaned_data.get("allowed_ips", "")
        prefixes = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
        for prefix in prefixes:
            try:
                ipaddress.ip_network(prefix, strict=False)
            except ValueError:
                raise forms.ValidationError(
                    _('"%(prefix)s" is not a valid IP address or CIDR prefix.') % {"prefix": prefix}
                ) from None
        return prefixes
