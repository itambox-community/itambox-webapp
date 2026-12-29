# This file is adapted from NetBox (https://github.com/netbox-community/netbox).
# Copyright (c) DigitalOcean, LLC.
# Licensed under the Apache License, Version 2.0.

import logging

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Column, Fieldset, Layout, Row
from django import forms
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _

from core.forms import BulkEditForm, FilterForm, TenantScopedFormMixin
from organization.forms.helpers import add_standard_buttons

from ..filters import UserFilterSet

# Import UserPreference from this app's models

logger = logging.getLogger(__name__)
User = get_user_model()


class UserForm(TenantScopedFormMixin, forms.ModelForm):
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"class": "form-control"}),
        required=False,
        help_text=_("Raw passwords are not stored. If editing a user, leave this blank to keep the current password."),
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "is_active", "can_login", "is_staff", "is_superuser"]
        help_texts = {
            "can_login": _(
                "If unchecked, this user cannot sign in with a password or SSO. "
                "API tokens and the account's active status are unaffected."
            ),
        }
        widgets = {
            "username": forms.TextInput(attrs={"class": "form-control"}),
            "first_name": forms.TextInput(attrs={"class": "form-control"}),
            "last_name": forms.TextInput(attrs={"class": "form-control"}),
            "email": forms.EmailInput(attrs={"class": "form-control"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "can_login": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "is_staff": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "is_superuser": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, user=None, can_administer_account=None, **kwargs):
        self.request_user = user
        super().__init__(*args, **kwargs)
        self.can_administer_account = self._account_security_authority(user, can_administer_account)
        # A password set on an EXISTING account replaces that account's credential,
        # and a Django password is global: it authenticates the person everywhere
        # they are a member, not only in the tenant whose role granted the
        # operator their permission. It is therefore the same class of global
        # account capability as is_staff / can_login below, and no tenant-scoped
        # permission can authorize it. Provisioning a NEW account has no existing
        # credential to replace and keeps the field.
        self.can_set_password = not (self.instance and self.instance.pk) or bool(
            self.request_user and self.request_user.is_superuser
        )
        if not self.can_set_password:
            del self.fields["password"]
        elif self.instance and self.instance.pk:
            self.fields["password"].required = False
            self.fields["password"].help_text = _("Leave blank to keep the current password.")
        else:
            self.fields["password"].required = True

        # Security check: only superusers can modify is_superuser, is_staff, and can_login
        # (login capability is a global account flag, not a per-tenant setting).
        if not self.request_user or not self.request_user.is_superuser:
            if "is_superuser" in self.fields:
                self.fields["is_superuser"].disabled = True
            if "is_staff" in self.fields:
                self.fields["is_staff"].disabled = True
            if "can_login" in self.fields:
                self.fields["can_login"].disabled = True

        self._lock_account_security_fields()

        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = True
        layout_rows = [
            Row(
                Column("username", css_class="col-md-8"),
                Column("is_active", css_class="col-md-4"),
                css_class="row g-3",
            )
        ]
        if self.can_set_password:
            layout_rows.append("password")
        layout_rows.extend(
            [
                Row(
                    Column("first_name", css_class="col-md-6"),
                    Column("last_name", css_class="col-md-6"),
                    css_class="row g-3",
                ),
                "email",
                Fieldset(
                    _("Permissions"),
                    Row(
                        Column("can_login", css_class="col-md-12"),
                        css_class="row g-3",
                    ),
                    Row(
                        Column("is_staff", css_class="col-md-6"),
                        Column("is_superuser", css_class="col-md-6"),
                        css_class="row g-3",
                    ),
                ),
            ]
        )
        self.helper.layout = Layout(*layout_rows)
        add_standard_buttons(self.helper, self.instance, "users:user_list")

    @staticmethod
    def _account_security_authority(user, can_administer_account):
        """Resolve whether this form may change account-security attributes.

        Account-security attributes (``email`` and ``is_active``) are global to
        the account: the email is the password-reset identity and ``is_active``
        blocks sign-in in every tenant, so a plain ``users.change_user`` must
        never authorize changing them on an existing account. The calling view
        computes ``can_administer_account`` with the same shared-tenant
        anchoring it uses for ``change_user``; when the kwarg is absent the
        gate fails closed (superuser only). Provisioning a NEW account keeps
        both fields editable.
        """
        if can_administer_account is None:
            return bool(user and user.is_superuser)
        return can_administer_account

    def _lock_account_security_fields(self):
        """Disable ``email``/``is_active`` on an existing account without authority.

        A disabled model-form field takes its initial value, so a crafted POST
        cannot change them either. Defense in depth: platform superuser and
        staff accounts stay locked for every non-superuser requester, even when
        the calling view passed ``can_administer_account=True``.
        """
        if not (self.instance and self.instance.pk):
            return
        if self.request_user and self.request_user.is_superuser:
            return
        privileged_target = bool(
            getattr(self.instance, "is_superuser", False) or getattr(self.instance, "is_staff", False)
        )
        if self.can_administer_account and not privileged_target:
            return
        for field_name in ("email", "is_active"):
            if field_name in self.fields:
                self.fields[field_name].disabled = True

    def clean_is_superuser(self):
        is_superuser = self.cleaned_data.get("is_superuser")
        if is_superuser and (not self.request_user or not self.request_user.is_superuser):
            if self.instance and self.instance.is_superuser:
                return is_superuser
            raise forms.ValidationError(_("Only superusers can grant superuser status."))
        return is_superuser

    def clean_is_staff(self):
        is_staff = self.cleaned_data.get("is_staff")
        if is_staff and (not self.request_user or not self.request_user.is_superuser):
            if self.instance and self.instance.is_staff:
                return is_staff
            raise forms.ValidationError(_("Only superusers can grant staff status."))
        return is_staff

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get("password")
        if password:
            user.set_password(password)
        if commit:
            user.save()
            self.save_m2m()
        return user


class UserFilterForm(FilterForm):
    filterset_class = UserFilterSet


class UserBulkEditForm(BulkEditForm):
    def __init__(self, *args, request_user=None, can_administer_account=None, **kwargs):
        self.request_user = request_user
        # Same fail-closed contract as UserForm: the calling view computes the
        # account-security authority; when the kwarg is absent only a superuser
        # passes.
        if can_administer_account is None:
            can_administer_account = bool(request_user and request_user.is_superuser)
        self.can_administer_account = can_administer_account
        if "model" not in kwargs:
            kwargs["model"] = get_user_model()
        super().__init__(*args, **kwargs)

        # Remove fields that should not be bulk editable
        forbidden_fields = {"password", "last_login", "username", "first_name", "last_name", "email", "date_joined"}
        for f in forbidden_fields:
            if f in self.fields:
                del self.fields[f]
        if "_selected_fields" in self.fields:
            self.fields["_selected_fields"].choices = [
                c for c in self.fields["_selected_fields"].choices if c[0] not in forbidden_fields
            ]

        self.fields["is_active"] = forms.NullBooleanField(
            required=False,
            label=_("Active"),
            widget=forms.Select(
                choices=(
                    (None, _("No change")),
                    (True, _("Yes")),
                    (False, _("No")),
                ),
                attrs={"class": "form-select"},
            ),
        )
        self.fields["is_staff"] = forms.NullBooleanField(
            required=False,
            label=_("Staff"),
            widget=forms.Select(
                choices=(
                    (None, _("No change")),
                    (True, _("Yes")),
                    (False, _("No")),
                ),
                attrs={"class": "form-select"},
            ),
        )
        self.fields["is_superuser"] = forms.NullBooleanField(
            required=False,
            label=_("Superuser"),
            widget=forms.Select(
                choices=(
                    (None, _("No change")),
                    (True, _("Yes")),
                    (False, _("No")),
                ),
                attrs={"class": "form-select"},
            ),
        )
        self.fields["can_login"] = forms.NullBooleanField(
            required=False,
            label=_("Can log in"),
            widget=forms.Select(
                choices=(
                    (None, _("No change")),
                    (True, _("Yes")),
                    (False, _("No")),
                ),
                attrs={"class": "form-select"},
            ),
        )

        # Security check: only superusers can modify is_superuser, is_staff, and can_login
        if not self.request_user or not self.request_user.is_superuser:
            for f in ("is_superuser", "is_staff", "can_login"):
                if f in self.fields:
                    self.fields[f].disabled = True
                    self.fields[f].widget.attrs["disabled"] = "disabled"

        # Security check: is_active is a global account flag (it blocks sign-in
        # in every tenant), so bulk-changing it requires the elevated
        # account-security permission, not just users.change_user.
        if not self.can_administer_account and "is_active" in self.fields:
            self.fields["is_active"].disabled = True
            self.fields["is_active"].widget.attrs["disabled"] = "disabled"

    def clean(self):
        cleaned_data = super().clean()
        selected_fields = self.data.getlist("_selected_fields") if self.data else []

        # Only superusers can change is_superuser / is_staff / can_login
        has_privilege_field_selected = any(f in selected_fields for f in ("is_superuser", "is_staff", "can_login"))
        if has_privilege_field_selected and (not self.request_user or not self.request_user.is_superuser):
            raise forms.ValidationError(_("Only superusers can grant or modify staff, superuser, or login status."))

        # is_active is account-security: selecting it requires the elevated
        # account-security permission, not just users.change_user.
        if "is_active" in selected_fields and not self.can_administer_account:
            raise forms.ValidationError(
                _("Only users holding the account security permission can change the active status.")
            )

        # Prevent non-nullable fields from being set to None if they are selected
        for field_name in ["is_active", "is_staff", "is_superuser", "can_login"]:
            if field_name in selected_fields:
                val = cleaned_data.get(field_name)
                # Superusers can edit these fields, so validate that they are
                # not None. Other users were gated above; only validate fields
                # that remain enabled for them (is_active for holders of the
                # account-security permission).
                if val is None and (self.request_user and self.request_user.is_superuser or field_name == "is_active"):
                    self.add_error(field_name, _("Select Yes or No for this field."))

        return cleaned_data
