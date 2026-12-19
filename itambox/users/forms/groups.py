# This file is adapted from NetBox (https://github.com/netbox-community/netbox).
# Copyright (c) DigitalOcean, LLC.
# Licensed under the Apache License, Version 2.0.

import logging

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Fieldset, Layout
from django import forms
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.forms import FilterForm, TenantScopedFormMixin
from organization.access import accessible_tenant_ids, get_descendant_tenant_group_ids
from organization.models import (
    Membership,
    Role,
    RoleGrant,
    RoleGrantScope,
    Tenant,
    TenantGroup,
)
from organization.services.role_grant_validation import validate_role_grant

from ..filters import UserGroupFilterSet

# Import UserPreference from this app's models
from ..models import GroupMembership, UserGroup

logger = logging.getLogger(__name__)
User = get_user_model()


# --------------------------------------------------------------------------- UserGroup
# UserGroup is an identity-layer construct (relocated here from organization/):
# provider-owned groups may be projected into managed tenants through RoleGrant scopes.


class GroupManagedRoleGrantForm(TenantScopedFormMixin, forms.Form):
    """One additive managed-scope segment of a group RoleGrant."""

    # Deliberate base-manager pickers, narrowed to the owner's managed graph.
    tenant_scoped_choice_exclusions = ("role", "scope_group", "assigned_tenants")

    SCOPE_EXPLICIT = "explicit"
    id = forms.IntegerField(required=False, widget=forms.HiddenInput)
    role = forms.ModelChoiceField(
        queryset=Role.objects.none(),
        required=False,
        label=_("Role"),
        widget=forms.Select(attrs={"class": "form-select managed-role"}),
    )
    managed_scope = forms.ChoiceField(
        choices=(
            (SCOPE_EXPLICIT, _("Specific tenants")),
            (RoleGrantScope.SCOPE_TENANT_GROUP, _("A tenant group and its subgroups")),
            (RoleGrantScope.SCOPE_ALL_MANAGED, _("All managed tenants")),
        ),
        initial=SCOPE_EXPLICIT,
        required=False,
        label=_("Coverage"),
        widget=forms.Select(attrs={"class": "form-select managed-scope"}),
    )
    scope_group = forms.ModelChoiceField(
        queryset=TenantGroup.objects.none(),
        required=False,
        label=_("Tenant group"),
        widget=forms.Select(attrs={"class": "form-select managed-scope-group"}),
    )
    assigned_tenants = forms.ModelMultipleChoiceField(
        queryset=Tenant.objects.none(),
        required=False,
        label=_("Specific tenants"),
        widget=forms.SelectMultiple(attrs={"class": "form-select managed-assigned-tenants"}),
    )

    def __init__(self, *args, owner=None, requesting_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._owner = owner
        self._requesting_user = requesting_user
        if owner is None:
            return
        # unscoped-objects: deliberate base-manager picker narrowed to the owner's roles
        self.fields["role"].queryset = Role.objects.filter(
            tenant=owner,
            deleted_at__isnull=True,
        ).order_by("name")
        # unscoped-objects: deliberate base-manager picker; tenant groups are validated against the owner's graph in clean()
        self.fields["scope_group"].queryset = TenantGroup.objects.filter(
            deleted_at__isnull=True,
        ).order_by("name")
        # unscoped-objects: deliberate base-manager picker narrowed to tenants managed by the owner
        self.fields["assigned_tenants"].queryset = Tenant.objects.filter(
            managed_by=owner,
            deleted_at__isnull=True,
        ).order_by("name")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("DELETE") or not cleaned.get("role"):
            return cleaned

        owner = self._owner
        role = cleaned["role"]
        if owner is None or not owner.is_provider:
            raise forms.ValidationError(_("Only a tenant that manages other tenants can assign group roles there."))
        if role.tenant_id != owner.pk:
            self.add_error("role", _("Choose a role from this group's tenant."))
            return cleaned

        scope = cleaned.get("managed_scope") or self.SCOPE_EXPLICIT
        cleaned["managed_scope"] = scope
        valid, requested_tenant_ids = self._requested_tenant_ids(cleaned, scope, owner)
        if not valid:
            return cleaned

        try:
            validate_role_grant(
                self._requesting_user,
                role,
                owner,
                scope_type=scope,
                requested_tenant_ids=requested_tenant_ids,
            )
        except forms.ValidationError as exc:
            raise forms.ValidationError(exc.messages) from None
        return cleaned

    def _requested_tenant_ids(self, cleaned, scope, owner):
        """Return ``(valid, tenant_ids)``; ``valid`` is False once an error was attached."""
        requested_tenant_ids = None
        if scope == RoleGrantScope.SCOPE_TENANT_GROUP:
            cleaned["assigned_tenants"] = []
            scope_group = cleaned.get("scope_group")
            if scope_group is None:
                self.add_error("scope_group", _("Pick a tenant group."))
                return False, None
            # unscoped-objects: base-manager picker narrowed to the managed graph of the owning provider tenant
            requested_tenant_ids = set(
                Tenant.objects.filter(
                    managed_by=owner,
                    group_id__in=get_descendant_tenant_group_ids(scope_group.pk),
                    deleted_at__isnull=True,
                ).values_list("pk", flat=True)
            )
        elif scope == self.SCOPE_EXPLICIT:
            cleaned["scope_group"] = None
            assigned = list(cleaned.get("assigned_tenants") or [])
            if not assigned:
                self.add_error("assigned_tenants", _("Pick at least one managed tenant."))
                return False, None
            if any(tenant.managed_by_id != owner.pk for tenant in assigned):
                self.add_error(
                    "assigned_tenants",
                    _("Choose only tenants managed by this group's tenant."),
                )
                return False, None
            requested_tenant_ids = {tenant.pk for tenant in assigned}
        else:
            cleaned["scope_group"] = None
            cleaned["assigned_tenants"] = []
        return True, requested_tenant_ids


class BaseGroupManagedRoleGrantFormSet(forms.BaseFormSet):
    """Reject duplicate scope targets while allowing additive rows per role."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        signatures = set()
        explicit_tenants_by_role = {}
        row_count_by_role = {}
        all_managed_roles = set()
        for form in self.forms:
            cleaned = self._active_cleaned_data(form)
            if cleaned is None:
                continue
            role_id = cleaned["role"].pk
            scope = cleaned.get("managed_scope") or GroupManagedRoleGrantForm.SCOPE_EXPLICIT
            row_count_by_role[role_id] = row_count_by_role.get(role_id, 0) + 1
            if scope == RoleGrantScope.SCOPE_ALL_MANAGED:
                all_managed_roles.add(role_id)
            signature = self._row_signature(cleaned, role_id, scope, explicit_tenants_by_role)
            if signature is not None and signature in signatures:
                raise forms.ValidationError(_("The same role and coverage are listed more than once."))
            if signature is not None:
                signatures.add(signature)
        if any(row_count_by_role[role_id] > 1 for role_id in all_managed_roles):
            raise forms.ValidationError(_("'All managed tenants' already covers every other selection for that role."))

    @staticmethod
    def _active_cleaned_data(form):
        if not hasattr(form, "cleaned_data"):
            return None
        cleaned = form.cleaned_data
        if cleaned.get("DELETE") or not cleaned.get("role"):
            return None
        return cleaned

    @staticmethod
    def _row_signature(cleaned, role_id, scope, explicit_tenants_by_role):
        if scope == RoleGrantScope.SCOPE_TENANT_GROUP:
            return (role_id, scope, cleaned["scope_group"].pk)
        if scope == RoleGrantScope.SCOPE_ALL_MANAGED:
            return (role_id, scope, None)
        tenant_ids = {tenant.pk for tenant in cleaned.get("assigned_tenants") or []}
        overlap = explicit_tenants_by_role.setdefault(role_id, set()) & tenant_ids
        if overlap:
            raise forms.ValidationError(_("The same role includes a managed tenant more than once."))
        explicit_tenants_by_role[role_id].update(tenant_ids)
        return None


GroupManagedRoleGrantFormSet = forms.formset_factory(
    GroupManagedRoleGrantForm,
    formset=BaseGroupManagedRoleGrantFormSet,
    extra=1,
    can_delete=True,
)

GROUP_MANAGED_FORMSET_PREFIX = "managed"


class UserGroupForm(TenantScopedFormMixin, forms.ModelForm):
    """Edit a tenant-owned group through canonical RBAC aggregates.

    The role picker authors own-tenant scopes; the managed formset adds explicit,
    tenant-group, or all-managed scopes to the same per-role grant. Members are
    tenant Membership rows, never global users. Manual group memberships are
    reconciled here while directory-managed rows remain owned by their source.
    """

    # Owner, role and tenant pickers are deliberate base-manager querysets
    # narrowed by the requesting user's authority; ``tenant`` stays required.
    tenant_scoped_choice_exclusions = ("tenant", "roles")

    name = forms.CharField(
        max_length=100,
        label=_("Name"),
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    description = forms.CharField(
        required=False,
        label=_("Description"),
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    roles = forms.ModelMultipleChoiceField(
        queryset=Role.objects.none(),
        required=False,
        label=_("Roles in this tenant"),
        widget=forms.SelectMultiple(attrs={"class": "form-select"}),
        help_text=_("Roles that group members receive in this tenant."),
    )
    members = forms.ModelMultipleChoiceField(
        queryset=Membership.objects.none(),
        required=False,
        label=_("Members"),
        widget=forms.SelectMultiple(attrs={"class": "form-select"}),
        help_text=_(
            "Only active members of this tenant can be added. Existing inactive members remain visible. "
            "To remove a directory-managed member, update the connected directory."
        ),
    )
    tenant = forms.ModelChoiceField(
        queryset=Tenant.objects.none(),
        required=True,
        label=_("Owning tenant"),
        widget=forms.Select(attrs={"class": "form-select"}),
        help_text=_("The tenant that owns this group and its members."),
    )
    is_active = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Active"),
    )

    class Meta:
        model = UserGroup
        fields = ["name", "description", "roles", "members", "tenant", "is_active"]

    @staticmethod
    def _role_label(role):
        return role.name

    @staticmethod
    def _membership_label(membership):
        user = membership.user
        label = user.get_full_name().strip() or user.username
        if user.email:
            label = f"{label} ({user.email})"
        if not membership.is_active:
            label = _("%(member)s [inactive]") % {"member": label}
        return label

    def __init__(self, *args, user=None, tenant=None, **kwargs):
        self._requesting_user = user
        super().__init__(*args, **kwargs)
        # ModelForm applies cleaned values to ``instance`` after ``clean()``.
        # Keep the persisted activation state explicitly so reactivation can be
        # treated as restoring every retained grant, not as a metadata-only edit.
        self._initial_is_active = self.instance.is_active if self.instance.pk else None
        self._submitted_owner_changed = False

        tenant_qs = self._manageable_tenants(user)
        owner = self._configure_owner_field(tenant, tenant_qs)
        if owner is not None:
            self._scope_owner_choices(owner)
        self.fields["roles"].label_from_instance = self._role_label
        self.fields["members"].label_from_instance = self._membership_label

        managed_initial = []
        if self.instance.pk:
            self.fields["roles"].initial = list(
                self.instance.role_grants.filter(
                    scopes__scope_type=RoleGrantScope.SCOPE_OWN,
                ).values_list("role_id", flat=True)
            )
            self.fields["members"].initial = list(
                self.instance.group_memberships.values_list("membership_id", flat=True)
            )
            managed_initial = self._managed_initial()

        self.managed_formset = self._build_managed_formset(owner, managed_initial)

        self.helper = FormHelper(self)
        self.helper.form_method = "post"
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.layout = Layout(
            Fieldset(
                str(_("Group details")),
                "tenant",
                "name",
                "description",
                "is_active",
            ),
            Fieldset(str(_("Roles in this tenant")), "roles"),
            Fieldset(str(_("Members")), "members"),
        )

    @staticmethod
    def _manageable_tenants(user):
        is_superuser = bool(user is None or user.is_superuser)
        # unscoped-objects: deliberate base-manager owner picker narrowed by the requesting user's authority
        tenant_qs = Tenant.objects.filter(deleted_at__isnull=True).order_by("name")
        if not is_superuser:
            manageable_ids = [
                candidate.pk
                for candidate in tenant_qs.filter(pk__in=accessible_tenant_ids(user))
                if user.has_perm("users.add_usergroup", obj=candidate)
            ]
            tenant_qs = tenant_qs.filter(pk__in=manageable_ids)
        return tenant_qs

    def _configure_owner_field(self, tenant, tenant_qs):
        owner = None
        if self.instance.pk:
            owner = self.instance.tenant
            if self.is_bound:
                raw_owner = self.data.get("tenant")
                self._submitted_owner_changed = raw_owner not in (None, "") and str(raw_owner) != str(owner.pk)
            # unscoped: an existing group keeps rendering its owner even if that tenant was soft-deleted
            self.fields["tenant"].queryset = Tenant.all_objects.filter(pk=owner.pk)
            self.fields["tenant"].initial = owner.pk
            self.fields["tenant"].disabled = True
        else:
            self.fields["tenant"].queryset = tenant_qs
            if self.is_bound:
                try:
                    owner = tenant_qs.filter(pk=self.data.get("tenant")).first()
                except (TypeError, ValueError):
                    owner = None
            elif tenant is not None and tenant_qs.filter(pk=tenant.pk).exists():
                owner = tenant
                self.fields["tenant"].initial = tenant.pk
        return owner

    def _scope_owner_choices(self, owner):
        # unscoped-objects: deliberate base-manager role picker narrowed to the owning tenant
        self.fields["roles"].queryset = (
            Role.objects.filter(
                tenant=owner,
                deleted_at__isnull=True,
            )
            .select_related("tenant")
            .order_by("name")
        )
        membership_qs = Membership.objects.filter(tenant=owner)
        if self.instance.pk:
            membership_qs = membership_qs.filter(
                Q(is_active=True) | Q(group_memberships__user_group=self.instance)
            ).distinct()
        else:
            membership_qs = membership_qs.filter(is_active=True)
        self.fields["members"].queryset = membership_qs.select_related(
            "user",
            "tenant",
        ).order_by(
            "user__last_name",
            "user__first_name",
            "user__username",
        )

    def _managed_initial(self):
        rows = []
        grants = self.instance.role_grants.select_related("role").prefetch_related("scopes")
        for grant in grants:
            scopes = [scope for scope in grant.scopes.all() if scope.scope_type != RoleGrantScope.SCOPE_OWN]
            explicit_tenant_ids = [
                scope.tenant_id
                for scope in scopes
                if scope.scope_type == RoleGrantScope.SCOPE_TENANT and scope.tenant_id
            ]
            if explicit_tenant_ids:
                rows.append(
                    {
                        "id": grant.pk,
                        "role": grant.role_id,
                        "managed_scope": GroupManagedRoleGrantForm.SCOPE_EXPLICIT,
                        "assigned_tenants": explicit_tenant_ids,
                    }
                )
            for scope in scopes:
                if scope.scope_type == RoleGrantScope.SCOPE_TENANT_GROUP:
                    rows.append(
                        {
                            "id": grant.pk,
                            "role": grant.role_id,
                            "managed_scope": RoleGrantScope.SCOPE_TENANT_GROUP,
                            "scope_group": scope.tenant_group_id,
                        }
                    )
                elif scope.scope_type == RoleGrantScope.SCOPE_ALL_MANAGED:
                    rows.append(
                        {
                            "id": grant.pk,
                            "role": grant.role_id,
                            "managed_scope": RoleGrantScope.SCOPE_ALL_MANAGED,
                        }
                    )
        return rows

    def _build_managed_formset(self, owner, initial):
        if owner is None or not owner.is_provider:
            return None
        form_kwargs = {
            "owner": owner,
            "requesting_user": self._requesting_user,
        }
        if self.is_bound:
            return GroupManagedRoleGrantFormSet(
                self.data,
                self.files,
                prefix=GROUP_MANAGED_FORMSET_PREFIX,
                form_kwargs=form_kwargs,
            )
        return GroupManagedRoleGrantFormSet(
            initial=initial,
            prefix=GROUP_MANAGED_FORMSET_PREFIX,
            form_kwargs=form_kwargs,
        )

    def is_valid(self):
        form_valid = super().is_valid()
        formset_valid = True
        if self.managed_formset is not None:
            formset_valid = self.managed_formset.is_valid()
        return form_valid and formset_valid

    def clean(self):
        cleaned_data = super().clean()
        owner = cleaned_data.get("tenant")

        if owner is None:
            self.add_error("tenant", _("Choose the tenant that owns this user group."))
            return cleaned_data

        if self.instance.pk and (owner.pk != self.instance.tenant_id or self._submitted_owner_changed):
            self.add_error("tenant", _("The tenant that owns a user group cannot be changed."))

        roles = list(cleaned_data.get("roles") or [])
        if any(role.tenant_id != owner.pk for role in roles):
            self.add_error(
                "roles",
                _("Choose only roles owned by the group's tenant."),
            )

        memberships = list(cleaned_data.get("members") or [])
        existing_member_ids = set(
            self.instance.group_memberships.values_list("membership_id", flat=True) if self.instance.pk else []
        )
        if any(
            membership.tenant_id != owner.pk or (not membership.is_active and membership.pk not in existing_member_ids)
            for membership in memberships
        ):
            self.add_error(
                "members",
                _("New group members must be active members of the group's tenant."),
            )

        existing_own_role_ids = set(
            self.instance.role_grants.filter(
                scopes__scope_type=RoleGrantScope.SCOPE_OWN,
            ).values_list("role_id", flat=True)
            if self.instance.pk
            else []
        )
        selected_role_ids = {role.pk for role in roles}
        selected_member_ids = {membership.pk for membership in memberships}

        # A new role affects every existing member; a new member inherits every
        # selected grant. Reactivating the group restores every retained role to
        # every existing member, so all selected own-scope roles must pass the
        # same escalation guard even though their grant rows already existed.
        role_ids_to_validate = selected_role_ids - existing_own_role_ids
        reactivating = bool(self.instance.pk and self._initial_is_active is False and cleaned_data.get("is_active"))
        if reactivating or selected_member_ids - existing_member_ids:
            role_ids_to_validate = selected_role_ids

        role_by_id = {role.pk: role for role in roles}
        errors = []
        for role_id in role_ids_to_validate:
            try:
                validate_role_grant(
                    self._requesting_user,
                    role_by_id[role_id],
                    owner,
                    scope_type=RoleGrantScope.SCOPE_OWN,
                )
            except forms.ValidationError as exc:
                errors.extend(exc.messages)
        if errors:
            self.add_error(None, forms.ValidationError(list(dict.fromkeys(errors))))

        return cleaned_data

    def save(self, commit=True):
        with transaction.atomic():
            group = super().save(commit=commit)
            if commit:
                self._sync_group_aggregate(group)
            else:
                django_save_m2m = self.save_m2m

                def save_m2m():
                    django_save_m2m()
                    self._sync_group_aggregate(self.instance)

                self.save_m2m = save_m2m
        return group

    def _sync_group_aggregate(self, group):
        with transaction.atomic():
            self._sync_role_grants(group)
            self._sync_manual_memberships(group)

    def _sync_role_grants(self, group):
        roles_by_id, desired_scopes = self._desired_role_scopes()

        existing = {
            grant.role_id: grant for grant in group.role_grants.select_related("role").prefetch_related("scopes")
        }
        for role_id, grant in existing.items():
            if role_id not in desired_scopes:
                grant.delete()

        for role_id, scope_keys in desired_scopes.items():
            grant = existing.get(role_id)
            if grant is None:
                grant = RoleGrant(
                    user_group=group,
                    role=roles_by_id[role_id],
                    granted_by=self._requesting_user,
                )
                grant.save()
            self._reconcile_grant_scopes(grant, scope_keys)

    def _desired_role_scopes(self):
        own_roles = list(self.cleaned_data.get("roles") or [])
        roles_by_id = {role.pk: role for role in own_roles}
        desired_scopes = {role.pk: {(RoleGrantScope.SCOPE_OWN, None, None)} for role in own_roles}

        if self.managed_formset is not None:
            for form in self.managed_formset.forms:
                if not hasattr(form, "cleaned_data"):
                    continue
                cleaned = form.cleaned_data
                if cleaned.get("DELETE") or not cleaned.get("role"):
                    continue
                role = cleaned["role"]
                roles_by_id[role.pk] = role
                desired_scopes.setdefault(role.pk, set()).update(self._managed_scope_keys(cleaned))
        return roles_by_id, desired_scopes

    @staticmethod
    def _managed_scope_keys(cleaned):
        scope = cleaned.get("managed_scope") or GroupManagedRoleGrantForm.SCOPE_EXPLICIT
        if scope == RoleGrantScope.SCOPE_ALL_MANAGED:
            return {(RoleGrantScope.SCOPE_ALL_MANAGED, None, None)}
        if scope == RoleGrantScope.SCOPE_TENANT_GROUP:
            return {(RoleGrantScope.SCOPE_TENANT_GROUP, None, cleaned["scope_group"].pk)}
        return {(RoleGrantScope.SCOPE_TENANT, tenant.pk, None) for tenant in cleaned.get("assigned_tenants") or []}

    @staticmethod
    def _reconcile_grant_scopes(grant, scope_keys):
        existing_scopes = {
            (scope.scope_type, scope.tenant_id, scope.tenant_group_id): scope for scope in grant.scopes.all()
        }
        for key, scope in existing_scopes.items():
            if key not in scope_keys:
                scope.delete()
        for scope_type, tenant_id, tenant_group_id in scope_keys:
            if (scope_type, tenant_id, tenant_group_id) in existing_scopes:
                continue
            RoleGrantScope.objects.create(
                role_grant=grant,
                scope_type=scope_type,
                tenant_id=tenant_id,
                tenant_group_id=tenant_group_id,
            )

    def _sync_manual_memberships(self, group):
        memberships = list(self.cleaned_data.get("members") or [])
        selected_ids = {membership.pk for membership in memberships}
        existing = {row.membership_id: row for row in group.group_memberships.select_related("membership")}
        for membership_id, row in existing.items():
            if membership_id not in selected_ids and row.source == GroupMembership.SOURCE_MANUAL:
                row.delete()
        for membership in memberships:
            if membership.pk in existing:
                continue
            GroupMembership.objects.create(
                user_group=group,
                membership=membership,
                source=GroupMembership.SOURCE_MANUAL,
                added_by=self._requesting_user,
            )


class UserGroupFilterForm(FilterForm):
    filterset_class = UserGroupFilterSet


class UserGroupAssignUsersForm(TenantScopedFormMixin, forms.Form):
    """Pick active members of the group's owning tenant."""

    memberships = forms.ModelMultipleChoiceField(
        queryset=Membership.objects.none(),
        required=True,
        label=_("Tenant memberships"),
        widget=forms.SelectMultiple(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["memberships"].queryset = (
            Membership.objects.filter(
                tenant_id=group.tenant_id,
                is_active=True,
            )
            .select_related("user", "tenant")
            .order_by(
                "user__last_name",
                "user__first_name",
                "user__username",
            )
        )
        self.fields["memberships"].label_from_instance = UserGroupForm._membership_label
