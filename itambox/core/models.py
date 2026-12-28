# Standard library
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import uuid
from collections import Counter
from datetime import timedelta
from operator import attrgetter

# Third-party / Django
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models, router, transaction
from django.db.models import signals, sql
from django.db.models.deletion import Collector
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from core.choices import IntegrationConfigType, IntegrationTestStatus, JobStatusChoices, ObjectChangeActionChoices
from core.context import get_current_request_id, get_current_user
from core.crypto import decrypt_string, encrypt_string
from core.email_domains import PUBLIC_EMAIL_DOMAINS, normalize_domain
from core.managers import (
    ExplicitScopeAllObjectsManager,
    ExplicitScopeManager,
    ExplicitScopeSoftDeleteManager,
    get_current_tenant,
)
from core.mixins import (
    CloneableMixin,
    ExportableMixin,
    FileAttachmentMixin,
    ImageAttachmentMixin,
    JournalingMixin,
    SoftDeleteMixin,
    TaggableMixin,
)
from core.oidc_identity import oidc_audit_excluded_fields, oidc_audit_object_repr
from core.serialization import serialize_object
from core.tenant_scope import build_accessible_tenant_permissions_map, get_descendant_tenant_group_ids
from core.validators import CustomValidator, ui_saml_metadata_forbidden_sources, ui_saml_metadata_refused

# Local application
from itambox.registry import registry

logger = logging.getLogger(__name__)


class _AuthorizedCollector(Collector):
    """Django 5.2 Collector that writes through raw SQL queries.

    Hard delete must reach rows whose queryset ``update()``/``delete()`` are
    denied (the inventory assignment querysets), so the fast-delete and
    field-update steps use ``sql`` queries directly instead of a permit.
    """

    def delete(self):  # mirrors django.db.models.deletion.Collector.delete
        for model, instances in self.data.items():
            self.data[model] = sorted(instances, key=attrgetter("pk"))
        self.sort()
        deleted_counter = Counter()

        if len(self.data) == 1 and len(instances) == 1:
            instance = list(instances)[0]
            if self.can_fast_delete(instance):
                with transaction.mark_for_rollback_on_error(self.using):
                    count = sql.DeleteQuery(model).delete_batch([instance.pk], self.using)
                setattr(instance, model._meta.pk.attname, None)
                return count, {model._meta.label: count}

        with transaction.atomic(using=self.using, savepoint=False):
            for model, obj in self.instances_with_model():
                if not model._meta.auto_created:
                    signals.pre_delete.send(
                        sender=model,
                        instance=obj,
                        using=self.using,
                        origin=self.origin,
                    )

            for queryset in self.fast_deletes:
                count = sql.DeleteQuery(queryset.model).delete_batch(
                    list(queryset.values_list("pk", flat=True)), self.using
                )
                if count:
                    deleted_counter[queryset.model._meta.label] += count

            for (field, value), instances_list in self.field_updates.items():
                pks = set()
                model = None
                for instances in instances_list:
                    model = field.model
                    if isinstance(instances, models.QuerySet):
                        pks.update(instances.values_list("pk", flat=True))
                    else:
                        pks.update(obj.pk for obj in instances)
                if pks:
                    sql.UpdateQuery(model).update_batch(list(pks), {field.name: value}, self.using)

            for instances in self.data.values():
                instances.reverse()

            for model, instances in self.data.items():
                query = sql.DeleteQuery(model)
                pk_list = [obj.pk for obj in instances]
                count = query.delete_batch(pk_list, self.using)
                if count:
                    deleted_counter[model._meta.label] += count
                if not model._meta.auto_created:
                    for obj in instances:
                        signals.post_delete.send(
                            sender=model,
                            instance=obj,
                            using=self.using,
                            origin=self.origin,
                        )

        for model, instances in self.data.items():
            for instance in instances:
                setattr(instance, model._meta.pk.attname, None)
        return sum(deleted_counter.values()), dict(deleted_counter)


def _hard_delete_instance(instance, using):
    collector = _AuthorizedCollector(using=using, origin=instance)
    collector.collect([instance])
    return collector.delete()


class BaseModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()

        CustomValidator.validate_object(self)


class ObjectChange(models.Model):
    # Tenant-scoped so one tenant cannot read another tenant's change history
    # (which includes full field-level prechange/postchange snapshots). Rows with
    # tenant=None are system/global changes (global catalogue / system config);
    # allow_global_tenant below makes those — and only those — visible to every
    # tenant, mirroring how the global objects themselves are shared.
    # Explicit scope: readers call ``ObjectChange.objects.for_scope(Scope.current())``.
    objects = ExplicitScopeManager()
    allow_global_tenant = True

    tenant = models.ForeignKey(
        to="organization.Tenant",
        on_delete=models.SET_NULL,
        related_name="+",
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Tenant"),
    )
    time = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="changes",
        blank=True,
        null=True,
        verbose_name=_("User"),
    )
    user_name = models.CharField(max_length=150, editable=False)
    request_id = models.UUIDField(editable=False)
    action = models.CharField(
        max_length=50,
        choices=ObjectChangeActionChoices(),
        db_index=True,
        verbose_name=_("Action"),
    )
    changed_object_type = models.ForeignKey(to=ContentType, on_delete=models.PROTECT, related_name="+")
    changed_object_id = models.PositiveBigIntegerField(db_index=True)
    changed_object = GenericForeignKey(ct_field="changed_object_type", fk_field="changed_object_id")
    related_object_type = models.ForeignKey(
        to=ContentType, on_delete=models.PROTECT, related_name="+", blank=True, null=True
    )
    related_object_id = models.PositiveBigIntegerField(blank=True, null=True, db_index=True)
    related_object = GenericForeignKey(ct_field="related_object_type", fk_field="related_object_id")
    object_repr = models.CharField(max_length=200, editable=False)
    prechange_data = models.JSONField(editable=False, blank=True, null=True)
    postchange_data = models.JSONField(editable=False, blank=True, null=True)
    object_type_repr = models.CharField(max_length=100, editable=False, blank=True, null=True)

    class Meta:
        ordering = ["-time"]
        indexes = [
            models.Index(fields=["changed_object_type", "changed_object_id"]),
            models.Index(fields=["related_object_type", "related_object_id"]),
        ]

    def __str__(self):
        action_label = self.get_action_display()
        return (
            f"{self.changed_object_type} {self.object_repr} {action_label} by "
            f"{self.user_name} at {self.time:%Y-%m-%d %H:%M:%S}"
        )

    def get_absolute_url(self):
        return reverse("objectchange", args=[self.pk])

    def save(self, *args, **kwargs):
        if not self.object_type_repr:
            self.object_type_repr = f"{self.changed_object_type.app_label} | {self.changed_object_type.model}"
        super().save(*args, **kwargs)

    def get_changed_object_url(self):
        if hasattr(self.changed_object, "get_absolute_url"):
            return self.changed_object.get_absolute_url()
        return None


# Per-request cache of validated user pks for the changelog. Keyed on request_id
# so it auto-invalidates when a new request/task begins (no cross-request leak).
_user_validation_cache = contextvars.ContextVar("user_validation_cache", default=None)


def write_object_change(
    *,
    instance: object,
    action: str,
    user: object | None,
    request_id: object,
    change_tenant: object | None,
    prechange_data: dict[str, object] | None = None,
    postchange_data: dict[str, object] | None = None,
) -> object:
    """Create the ``ObjectChange`` audit row for a logged change.

    Single source of truth for the audit-row payload shape, shared by
    ``ChangeLoggingMixin._log_change`` and the auth-``User`` signal receivers
    (``users/signals.py`` — ``User`` cannot inherit the mixin). Each caller resolves
    ``user``/``change_tenant`` itself (their rules differ) and passes them in; this builds
    the row from the instance.
    """
    ct = ContentType.objects.get_for_model(instance.__class__)
    return ObjectChange._base_manager.create(
        tenant=change_tenant,
        user=user,
        user_name=user.username if user else "System",
        request_id=request_id,
        action=action,
        changed_object_type=ct,
        changed_object_id=instance.pk,
        object_repr=oidc_audit_object_repr(
            instance=instance,
            app_label=ct.app_label,
            model=ct.model,
            default=str(instance)[:200],
        ),
        object_type_repr=f"{ct.app_label} | {ct.model}",
        prechange_data=prechange_data,
        postchange_data=postchange_data,
    )


class ChangeLoggingMixin:
    _change_logging_excluded_fields = ["updated_at"]

    # Optional ORM path (e.g. 'asset__tenant') used to derive the changelog
    # tenant for models that carry no `tenant` field/property of their own.
    # Resolved on the instance before the ambient-request-tenant fallback so the
    # change is attributed to the object's owning tenant rather than whichever
    # tenant happens to be active on the request.
    changelog_tenant_lookup = None

    # Tenant-less global/shared models (catalogue, system config) set this True so
    # their changes are attributed to tenant=None — recorded once, system-wide —
    # instead of the ambient request tenant (which fragments the history across
    # whichever tenant happened to be active). ObjectChange.allow_global_tenant=True
    # then surfaces these tenant=None rows to every tenant (shared-catalogue pattern).
    changelog_global = False

    def __init__(self, *args, **kwargs):
        self._changelog_action = None
        self._changelog_message = ""
        self._prechange_snapshot = None
        super().__init__(*args, **kwargs)

    def _serialize_for_change(self, instance):
        return serialize_object(
            instance,
            exclude_fields=oidc_audit_excluded_fields(self._change_logging_excluded_fields),
        )

    def snapshot(self):
        self._prechange_snapshot = self._serialize_for_change(self)

    def _log_change(self, action, prechange_data=None, postchange_data=None, message="", user=None):
        # ``user`` overrides the acting user for this row (e.g. an explicit actor
        # passed to log_m2m_change); otherwise the ambient request user is used.
        if user is None:
            user = get_current_user()
        request_id = get_current_request_id()

        if not request_id:
            self._handle_missing_change_context(action)
            return

        if user:
            cache = _user_validation_cache.get()
            if cache is None or cache[0] != request_id:
                cache = (request_id, set())
                _user_validation_cache.set(cache)
            validated = cache[1]
            if user.pk not in validated:
                User = get_user_model()
                if User.objects.filter(pk=user.pk).exists():
                    validated.add(user.pk)
                else:
                    user = None

        # Attribute the change to a tenant so the changelog can be scoped. Prefer
        # the changed object's own tenant (works for both direct `tenant` fields
        # and relation-derived `tenant` properties); next follow an explicit
        # `changelog_tenant_lookup` ORM path for objects whose owning tenant lives
        # on a relation (e.g. AssetAudit -> asset.tenant); finally fall back to the
        # active request tenant for objects that carry no tenant of their own.

        try:
            change_tenant = getattr(self, "tenant", None)
        except ObjectDoesNotExist:
            # A relation-derived `tenant` whose link target is gone has no tenant to attribute.
            change_tenant = None
        if change_tenant is None and self.changelog_tenant_lookup:
            change_tenant = self._resolve_changelog_tenant(self.changelog_tenant_lookup)
        # Shared models (changelog_global) record changes against tenant=None
        # (system-wide, surfaced to all tenants via ObjectChange.allow_global_tenant);
        # everything else — including tenant-group-scoped rows, which are shared
        # with a bounded audience rather than system-wide — falls back to the
        # ambient request tenant so snapshots never leak across that audience.
        if change_tenant is None and not self._logs_changes_globally():
            change_tenant = get_current_tenant()

        # Tenant-group-scoped rows edited with no single-tenant anchor (a group
        # workspace, a background task) must not become tenant=None "global"
        # rows either: fan the audit row out to every live tenant in the group's
        # subtree so the snapshot stays visible to exactly that bounded audience.
        self._write_audit_rows(
            action=action,
            user=user,
            request_id=request_id,
            change_tenant=change_tenant,
            prechange_data=prechange_data,
            postchange_data=postchange_data,
        )

    def _handle_missing_change_context(self, action):
        """Refuse to silently drop an audit entry when no execution context is set.

        Audited writes run inside a request or a ``TaskContext`` (state-changing
        management commands enter one via ``SystemTaskCommand``); a missing
        request id therefore means a code path forgot to establish its scope,
        not a legitimate no-op. Dev and test runs raise so the gap fails loudly;
        production keeps serving and logs at WARNING, because a broken execution
        context must not take the instance down.
        """
        if settings.DEBUG or getattr(settings, "IS_TESTING", False):
            raise RuntimeError(
                "Change logging attempted without an execution context "
                f"(model={self.__class__.__name__} object_id={self.pk} action={action}). "
                "Enter a request or TaskContext instead of skipping the audit entry."
            )
        logger.warning(
            "Change log entry skipped: no execution context model=%s object_id=%s action=%s",
            self.__class__.__name__,
            self.pk,
            action,
        )

    def _write_audit_rows(self, *, action, user, request_id, change_tenant, prechange_data, postchange_data):
        for audience_tenant in self._audit_row_tenants(change_tenant):
            write_object_change(
                instance=self,
                action=action,
                user=user,
                request_id=request_id,
                change_tenant=audience_tenant,
                prechange_data=prechange_data,
                postchange_data=postchange_data,
            )

    def _logs_changes_globally(self):
        """True when this row's changes belong system-wide (tenant=None).

        ``changelog_global`` models log without a tenant, but a tenant-group-scoped
        row (tenant=None, tenant_group set) is shared with a bounded audience,
        not system-wide: those attribute to the ambient request tenant so their
        full pre/post snapshots never surface to every tenant through
        ``ObjectChange.allow_global_tenant``.
        """
        if getattr(self, "tenant_group_id", None) is not None:
            return False
        return bool(self.changelog_global)

    def _audit_row_tenants(self, change_tenant):
        """The tenant(s) this change's audit row(s) are written against.

        ``[None]`` (one system-wide row) only for genuine global/shared changes.
        A tenant-group-scoped row that resolved to no single-tenant anchor fans
        out to every live tenant of its group's subtree (descendant groups
        included) — never a tenant=None row for a bounded-audience object.
        """
        if change_tenant is None and getattr(self, "tenant_group_id", None) is not None:
            return list(self._tenant_group_audience())
        return [change_tenant]

    def _tenant_group_audience(self):
        """Live tenants inside this row's tenant-group subtree."""
        Tenant = apps.get_model("organization", "Tenant")
        group_ids = get_descendant_tenant_group_ids(self.tenant_group_id)
        return Tenant._base_manager.filter(group_id__in=group_ids, deleted_at__isnull=True)

    def _resolve_changelog_tenant(self, lookup):
        # Follow a double-underscore ORM path (e.g. 'asset__tenant') on the
        # instance, walking already-loaded relations where possible. Returns None
        # null-safely if any hop is missing so callers fall through to the next
        # fallback rather than raising on orphaned/partial relations.
        obj = self
        for attr in lookup.split("__"):
            try:
                obj = getattr(obj, attr, None)
            except ObjectDoesNotExist:
                return None
            if obj is None:
                return None
        return obj

    def log_m2m_change(self, field_name, new_values, actor=None):
        """Apply an M2M ``.set()`` and record it in the changelog.

        ``save()``/``delete()`` cannot capture many-to-many edits: Django fires
        ``m2m_changed`` AFTER ``save()`` returns, so a plain ``field.set(...)``
        leaves the audit trail showing the pre-edit (often empty) set. Any AUDITED
        M2M mutation must go through here. It captures a full prechange snapshot
        (M2M ids included, via ``serialize_object``), applies the change, captures
        the postchange snapshot, and writes exactly ONE attributed ``ObjectChange``
        UPDATE — but only when the set actually changes, so an unchanged re-apply
        writes nothing (no duplicate/no-op rows). ``actor`` overrides the changelog
        user for this write (else the ambient request user). Returns ``True`` when a
        change was applied and logged, ``False`` on a no-op.
        """
        # Read the current + target ids through the UNSCOPED through table. Reading
        # the related manager (``field.values_list``) would apply the related
        # model's own manager — which for a tenant-scoped target (e.g. Tenant) fails
        # closed to nothing outside its tenant context, so the snapshot would show
        # an empty set even though rows exist. serialize_object() has the same blind
        # spot, so the M2M key is overridden with the true ids below.
        m2m_field = self._meta.get_field(field_name)
        through = m2m_field.remote_field.through
        source_fn = m2m_field.m2m_field_name()
        target_col = m2m_field.m2m_reverse_field_name() + "_id"
        current_ids = sorted(through._base_manager.filter(**{source_fn: self}).values_list(target_col, flat=True))
        target_ids = sorted({getattr(v, "pk", v) for v in (new_values or [])})
        if target_ids == current_ids:
            return False
        prechange = self._serialize_for_change(self)
        prechange[field_name] = current_ids
        getattr(self, field_name).set(list(new_values or []))
        postchange = self._serialize_for_change(self)
        postchange[field_name] = target_ids
        self._log_change(
            action=ObjectChangeActionChoices.ACTION_UPDATE,
            prechange_data=prechange,
            postchange_data=postchange,
            user=actor,
        )
        return True

    def _reset_changelog_state(self):
        """Clear per-operation audit state so it cannot leak into the next write on this instance."""
        self._changelog_action = None
        self._changelog_message = ""
        self._prechange_snapshot = None

    def save(self, *args, **kwargs):
        # The audited write, its change log and the outbox event row commit or roll back
        # together, also for autocommit callers (plain form saves, management commands).
        try:
            with self._audited_write_transaction():
                self._save_logged(*args, **kwargs)
        finally:
            self._reset_changelog_state()

    def _audited_write_transaction(self):
        """Open a transaction only when the caller has none.

        Inside a caller's transaction the audited write already commits or rolls back with it;
        wrapping again (without a savepoint) would poison that transaction whenever the caller
        catches a validation or protection error raised by the write.
        """
        using = router.db_for_write(type(self), instance=self)
        if transaction.get_connection(using).in_atomic_block:
            return contextlib.nullcontext()
        return transaction.atomic(using=using)

    def _save_logged(self, *args, **kwargs):
        if not get_current_request_id():
            super().save(*args, **kwargs)
            return

        is_creation = self._state.adding
        prechange_data = None

        if not is_creation:
            if self._prechange_snapshot is not None:
                prechange_data = self._prechange_snapshot
            else:
                # Use the unfiltered base manager: the changelog must capture the
                # pre-change state even when the active tenant context or soft-delete
                # filters would hide the row from the default manager.
                original_instance = self.__class__._base_manager.filter(pk=self.pk).first()
                if original_instance is not None:
                    prechange_data = self._serialize_for_change(original_instance)

        super().save(*args, **kwargs)

        action = self._changelog_action or (
            ObjectChangeActionChoices.ACTION_CREATE if is_creation else ObjectChangeActionChoices.ACTION_UPDATE
        )
        postchange_data = self._serialize_for_change(self)

        if action == ObjectChangeActionChoices.ACTION_UPDATE and prechange_data == postchange_data:
            return

        self._log_change(
            action=action,
            prechange_data=prechange_data,
            postchange_data=postchange_data,
            message=self._changelog_message,
        )

    def delete(self, *args, **kwargs):
        try:
            with self._audited_write_transaction():
                return self._delete_logged(*args, **kwargs)
        finally:
            self._reset_changelog_state()
            self._force_hard_delete = False

    def _delete_logged(self, *args, **kwargs):
        # Resolve force_hard_delete from EITHER the kwarg (a direct
        # delete(force_hard_delete=True) call) OR a flag stashed on the instance
        # by SoftDeleteMixin earlier in the MRO. Re-stash it for the partner mixin
        # and POP the kwarg so it never reaches models.Model.delete() (which
        # rejects it). This makes the two mixins order-independent: a hard delete
        # is change-logged whether ChangeLoggingMixin or SoftDeleteMixin runs
        # first. (Never treat a positional arg as the flag: positionally,
        # delete()'s first arg is Django's `using`.)

        force_hard = bool(kwargs.pop("force_hard_delete", False)) or getattr(self, "_force_hard_delete", False)
        self._force_hard_delete = force_hard

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)

        if not get_current_request_id():
            if force_hard:
                _hard_delete_instance(self, using)
            else:
                super().delete(*args, **kwargs)
            return

        is_soft_delete = isinstance(self, SoftDeleteMixin) and not force_hard
        if is_soft_delete:
            super().delete(*args, **kwargs)
            return

        if self._prechange_snapshot is not None:
            prechange_data = self._prechange_snapshot
        else:
            prechange_data = self._serialize_for_change(self)
        action = self._changelog_action or ObjectChangeActionChoices.ACTION_DELETE

        self._log_change(action=action, prechange_data=prechange_data, message=self._changelog_message)

        if force_hard:
            _hard_delete_instance(self, using)
        else:
            super().delete(*args, **kwargs)

    @classmethod
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        registry.register_feature(cls, "change_logging")

    def get_changelog_url(self):
        ct = ContentType.objects.get_for_model(self.__class__)
        return (
            reverse("objectchange_list")
            + "?"
            + urlencode(
                {
                    "changed_object_type": ct.pk,
                    "changed_object_id": self.pk,
                }
            )
        )


class NotificationQuerySet(models.QuerySet):
    def visible_to(self, user):
        """Rows ``user`` may see right now: the single read predicate (issue #1090).

        Tenant rows need a live grant covering a non-deleted tenant (superusers
        see every non-deleted tenant); personal rows only their recipient; global
        rows only while the recipient is staff or superuser. ``legacy`` rows and
        rows of other users never match.
        """
        if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
            return self.none()
        mine = self.filter(user=user)
        if user.is_superuser:
            live_ids = apps.get_model("organization", "Tenant")._base_manager.filter(deleted_at__isnull=True)
            tenant_q = models.Q(kind=Notification.KIND_TENANT, tenant_id__in=live_ids.values("pk"))
        else:
            now = timezone.now()
            covered = [
                tenant_id
                for tenant_id, (_perms, until) in build_accessible_tenant_permissions_map(user).items()
                if until is None or until > now
            ]
            tenant_q = models.Q(kind=Notification.KIND_TENANT, tenant_id__in=covered)
        personal_q = models.Q(kind=Notification.KIND_PERSONAL)
        if user.is_staff or user.is_superuser:
            personal_q |= models.Q(kind=Notification.KIND_GLOBAL)
        return mine.filter(tenant_q | personal_q)


class Notification(models.Model):
    KIND_TENANT = "tenant"
    KIND_PERSONAL = "personal"
    KIND_GLOBAL = "global"
    KIND_LEGACY = "legacy"
    KIND_CHOICES = [
        (KIND_TENANT, "Tenant"),
        (KIND_PERSONAL, "Personal"),
        (KIND_GLOBAL, "Global"),
        (KIND_LEGACY, "Legacy"),
    ]

    LEVEL_INFO = "info"
    LEVEL_WARNING = "warning"
    LEVEL_SUCCESS = "success"
    LEVEL_DANGER = "danger"

    LEVEL_CHOICES = [
        (LEVEL_INFO, "Info"),
        (LEVEL_WARNING, "Warning"),
        (LEVEL_SUCCESS, "Success"),
        (LEVEL_DANGER, "Danger"),
    ]

    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
        help_text=_("Target user for the notification. Null represents global broadcast alert."),
        verbose_name=_("User"),
    )
    subject = models.CharField(max_length=255, verbose_name=_("Subject"))
    message = models.TextField(verbose_name=_("Message"))
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, default=LEVEL_INFO, verbose_name=_("Level"))
    is_read = models.BooleanField(default=False, verbose_name=_("Is Read"))
    target_url = models.CharField(
        max_length=500, blank=True, help_text=_("Optional destination URL when clicked."), verbose_name=_("Target URL")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # Tenant that owns the content. CASCADE, never SET_NULL: a tenant row must not
    # turn into a tenantless (possibly visible) row when its tenant is hard-deleted.
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
        verbose_name=_("Tenant"),
    )
    kind = models.CharField(
        max_length=16,
        choices=KIND_CHOICES,
        db_default=KIND_LEGACY,
        default=KIND_LEGACY,
        verbose_name=_("Kind"),
    )

    objects = NotificationQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at",)
        verbose_name = "Notification"
        verbose_name_plural = "Notifications"
        indexes = [
            models.Index(fields=["user", "is_read"]),
        ]
        constraints = [
            models.CheckConstraint(
                name="core_notification_kind_tenant_consistent",
                condition=models.Q(kind="tenant", tenant__isnull=False)
                | (~models.Q(kind="tenant") & models.Q(tenant__isnull=True)),
            ),
            models.CheckConstraint(
                name="core_notification_user_required_unless_legacy",
                condition=models.Q(user__isnull=False) | models.Q(kind="legacy"),
            ),
        ]

    def __str__(self):
        return f"{self.subject} ({self.get_level_display()})"


class Job(ChangeLoggingMixin, BaseModel):
    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = JobStatusChoices()

    name = models.CharField(max_length=255, verbose_name=_("Name"))
    # Tenant the job was enqueued for. Null means a system-level job
    # (e.g. management commands); those are only visible to superusers.
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        related_name="jobs",
        null=True,
        blank=True,
        verbose_name=_("Tenant"),
    )
    model = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True, blank=True)
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    content_object = GenericForeignKey("model", "object_id")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True, verbose_name=_("Status")
    )
    data = models.JSONField(default=dict, blank=True, verbose_name=_("Data"))
    result = models.JSONField(null=True, blank=True, verbose_name=_("Result"))
    logs = models.TextField(blank=True, verbose_name=_("Logs"))
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    started = models.DateTimeField(null=True, blank=True, verbose_name=_("Started"))
    completed = models.DateTimeField(null=True, blank=True, verbose_name=_("Completed"))
    scheduled_for = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name=_("Scheduled For"))

    class Meta:
        ordering = ["-created"]
        verbose_name = _("Job")
        verbose_name_plural = _("Jobs")
        indexes = [
            models.Index(fields=["status", "scheduled_for"]),
        ]

    def __str__(self):
        return f"Job: {self.name} ({self.get_status_display()})"

    def get_absolute_url(self):
        return reverse("job_detail", kwargs={"pk": self.pk})

    def mark_running(self):
        """
        Atomically transition pending -> running. Returns False if the job is
        no longer pending (e.g. it was cancelled before the worker picked it
        up), in which case the caller must not execute the task.
        """
        started = timezone.now()
        updated = Job.objects.filter(pk=self.pk, status=self.STATUS_PENDING).update(
            status=self.STATUS_RUNNING,
            started=started,
        )
        if not updated:
            self.refresh_from_db(fields=["status", "started", "logs"])
            return False
        self.status = self.STATUS_RUNNING
        self.started = started
        return True

    def mark_completed(self, result=None):
        self.status = self.STATUS_COMPLETED
        self.completed = timezone.now()
        if result is not None:
            self.result = result
        self.save(update_fields=["status", "completed", "result"])

    def cancel(self, reason=""):
        """
        Atomically cancel a still-pending job. Returns False if a worker
        already picked it up (or it has finished) — a running task cannot
        be stopped from here.
        """
        completed = timezone.now()
        logs = f"{self.logs}\n{reason}" if self.logs else str(reason)
        updated = Job.objects.filter(pk=self.pk, status=self.STATUS_PENDING).update(
            status=self.STATUS_FAILED,
            completed=completed,
            logs=logs,
        )
        if not updated:
            self.refresh_from_db(fields=["status", "started", "completed"])
            return False
        self.status = self.STATUS_FAILED
        self.completed = completed
        self.logs = logs
        return True

    def mark_failed(self, error=None):
        self.status = self.STATUS_FAILED
        self.completed = timezone.now()
        if error:
            self.logs = f"{self.logs}\n{error}" if self.logs else str(error)
        self.save(update_fields=["status", "completed", "logs"])

    def append_log(self, message):
        timestamp = timezone.now().isoformat()
        entry = f"[{timestamp}] {message}"
        self.logs = f"{self.logs}\n{entry}" if self.logs else entry
        self.save(update_fields=["logs"])


#: Abandoned, unconsumed import previews expire after this window. Shared by
#: the opportunistic cleanup on upload and the scheduled cleanup task.
IMPORT_PREVIEW_TTL = timedelta(hours=24)


class ImportPreview(models.Model):
    """A server-side, single-use import preview.

    The parsed preview rows are persisted here (not only in the request
    session) so a confirmation can *atomically* claim the preview inside the
    same transaction that creates the import ``Job``. Two confirmations racing
    on the same preview then resolve to exactly one claim and one job: the
    conditional ``consumed_at IS NULL`` update matches a single row, the loser
    matches none and is rejected without a job, object or event.

    Not a ``ChangeLoggingMixin``: previews are transient scratch state, so their
    creation and cleanup deliberately emit no ``ObjectChange``/``Event``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The owning user; a preview is confirmable only by the user who built it.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="import_previews",
        verbose_name=_("User"),
    )
    # Tenant the preview is bound to; null means a system/global scope. A
    # confirmation into a different active tenant is refused.
    tenant = models.ForeignKey(
        "organization.Tenant",
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
        verbose_name=_("Tenant"),
    )
    app_label = models.CharField(max_length=100)
    model_name = models.CharField(max_length=100)
    payload = models.JSONField(default=list, blank=True, verbose_name=_("Rows"))
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("Import Preview")
        verbose_name_plural = _("Import Previews")
        indexes = [
            # Newest-first per-user (and tenant) listing + eviction bound.
            models.Index(
                fields=["user", "tenant", "consumed_at", "created_at"],
                name="core_import_user_id_4e2c6f_idx",
            ),
            # Opportunistic cleanup of consumed / expired rows.
            models.Index(fields=["user", "created_at"], name="core_import_user_id_9a1b3d_idx"),
        ]

    def __str__(self):
        return f"ImportPreview {self.pk} ({self.app_label}.{self.model_name})"


class EmailSettings(ChangeLoggingMixin, BaseModel):
    # Keep the encrypted SMTP password ciphertext out of the changelog JSON
    # (serialize_object would otherwise dump it into every ObjectChange row).
    _change_logging_excluded_fields = ["updated_at", "smtp_password"]
    # System-wide singleton (no tenant) — attribute changes globally, not to the
    # ambient request tenant.
    changelog_global = True

    smtp_host = models.CharField(max_length=255, default="localhost", verbose_name=_("SMTP Host"))
    smtp_port = models.PositiveIntegerField(default=25, verbose_name=_("SMTP Port"))
    smtp_use_tls = models.BooleanField(default=True, verbose_name=_("SMTP Use TLS"))
    smtp_username = models.CharField(max_length=255, blank=True, verbose_name=_("SMTP Username"))
    smtp_password = models.CharField(max_length=1000, blank=True, verbose_name=_("SMTP Password"))
    from_address = models.EmailField(max_length=255, default="itambox@localhost", verbose_name=_("From Address"))
    from_name = models.CharField(max_length=255, default="ITAMbox Notifications", verbose_name=_("From Name"))
    enabled = models.BooleanField(default=False, verbose_name=_("Enabled"))
    test_recipient = models.EmailField(
        max_length=255,
        blank=True,
        help_text=_("Email address for test notifications"),
        verbose_name=_("Test Recipient"),
    )

    class Meta:
        verbose_name = "Email Settings"
        verbose_name_plural = "Email Settings"

    def __str__(self):
        return f"Email Settings ({'Enabled' if self.enabled else 'Disabled'})"

    def save(self, *args, **kwargs):
        # System-wide singleton: one outbound SMTP config for the whole install.
        # Per-tenant *destinations* are configured on NotificationChannel.config['recipients'].
        self.pk = 1
        if self.smtp_password and not self.smtp_password.startswith("enc$"):
            self.smtp_password = encrypt_string(self.smtp_password)
        super().save(*args, **kwargs)

    @property
    def smtp_password_decrypted(self) -> str:
        if not self.smtp_password:
            return ""
        if self.smtp_password.startswith("enc$"):
            return decrypt_string(self.smtp_password)
        return self.smtp_password

    @classmethod
    def load(cls):
        return cls.objects.first()


class TenantIntegrationConfig(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    """Encrypted per-tenant (or install-wide) integration configuration (#1258).

    Runtime consumers resolve these rows through ``core.config_store`` together
    with the authoritative environment mappings (``ITAMBOX_TENANT_*_CONFIGS``
    and friends); the environment always wins whole-entry, never field-level.
    Secrets live exclusively in ``secrets_encrypted`` — the ``enc$``-prefixed
    Fernet ciphertext of a JSON object — and are decrypted in memory only:
    never in the shared cache and never in the changelog (excluded fields
    below). ``settings_data`` must hold non-secret keys only.
    """

    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()
    allow_global_tenant = True
    # Install-wide rows (tenant=None) attribute their changes to tenant=None
    # instead of the ambient request tenant; tenant rows keep their own tenant.
    changelog_global = True
    _change_logging_excluded_fields = [
        "updated_at",
        "secrets_encrypted",
        "last_tested_at",
        "last_test_status",
        "last_test_message",
    ]

    PER_TENANT_CONFIG_TYPES = frozenset(
        {
            IntegrationConfigType.OIDC,
            IntegrationConfigType.SAML,
            IntegrationConfigType.LDAP,
            IntegrationConfigType.INTUNE,
            IntegrationConfigType.LOGIN_DISCOVERY,
        }
    )
    GLOBAL_CONFIG_TYPES = frozenset({IntegrationConfigType.REQUISITION_AUTO_APPROVAL})

    tenant = models.ForeignKey(
        to="organization.Tenant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="integration_configs",
        verbose_name=_("Tenant"),
        help_text=_("Leave blank only for install-wide configuration types."),
    )
    config_type = models.CharField(
        max_length=32, choices=IntegrationConfigType(), db_index=True, verbose_name=_("Config Type")
    )
    enabled = models.BooleanField(default=True, verbose_name=_("Enabled"))
    settings_data = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Settings"),
        help_text=_("Non-secret configuration keys only; secrets belong in the encrypted secrets payload."),
    )
    secrets_encrypted = models.TextField(blank=True, editable=False)
    secrets_version = models.PositiveIntegerField(default=0, editable=False)
    secrets_updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_tested_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_test_status = models.CharField(
        max_length=16,
        choices=IntegrationTestStatus(),
        default=IntegrationTestStatus.UNTESTED,
        editable=False,
        verbose_name=_("Last Test Status"),
    )
    last_test_message = models.CharField(max_length=500, blank=True, editable=False)

    class Meta:
        verbose_name = _("Tenant Integration Config")
        verbose_name_plural = _("Tenant Integration Configs")
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "config_type"],
                condition=models.Q(deleted_at__isnull=True, tenant__isnull=False),
                name="unique_tenant_integration_config",
            ),
            models.UniqueConstraint(
                fields=["config_type"],
                condition=models.Q(deleted_at__isnull=True, tenant__isnull=True),
                name="unique_global_integration_config",
            ),
        ]

    def __str__(self):
        scope = self.tenant if self.tenant_id else _("Install-wide")
        return f"{scope} - {self.get_config_type_display()}"

    def clean(self):
        super().clean()
        if self.config_type in self.PER_TENANT_CONFIG_TYPES and self.tenant_id is None:
            raise ValidationError({"tenant": _("A tenant is required for this configuration type.")})
        if self.config_type in self.GLOBAL_CONFIG_TYPES and self.tenant_id is not None:
            raise ValidationError({"tenant": _("This configuration type is install-wide and must not name a tenant.")})
        if self.config_type == IntegrationConfigType.SAML:
            # Defense in depth behind the Admin Config UI form: a database row is
            # handed to pysaml2 at login time, so its metadata must be an
            # inline-only object. Any non-allowlisted source key with content
            # ("local" paths, "remote" URLs, "mdq"/"mdfile"/"loader" or unknown
            # keys) would make pysaml2 read arbitrary server files, perform
            # unpinned outbound fetches (SSRF) or import arbitrary classes; a
            # non-object payload (e.g. a pysaml2 list spec) or non-text
            # "inline" value is refused as well. Environment-managed entries do
            # not pass through this model and keep the full pysaml2 contract.
            settings_data = self.settings_data if isinstance(self.settings_data, dict) else {}
            metadata = settings_data.get("metadata")
            forbidden = ui_saml_metadata_forbidden_sources(metadata)
            if forbidden:
                raise ValidationError(
                    {
                        "settings_data": _(
                            "SAML metadata source(s) %(sources)s are not allowed in database-managed "
                            "configurations; use inline XML metadata instead."
                        )
                        % {"sources": ", ".join(str(key) for key in forbidden)}
                    }
                )
            if ui_saml_metadata_refused(metadata):
                raise ValidationError(
                    {
                        "settings_data": _(
                            'SAML metadata must be a JSON object with an "inline" XML string or list of XML strings.'
                        )
                    }
                )

    def get_secrets(self) -> dict:
        """The decrypted secrets payload; empty when no secrets are stored."""
        if not self.secrets_encrypted:
            return {}
        return json.loads(decrypt_string(self.secrets_encrypted))

    def set_secrets(self, values: dict) -> None:
        """Encrypt and store ``values``; bump the audit version only on change.

        ``secrets_version`` / ``secrets_updated_at`` are the non-secret audit
        signal that a secret was added, rotated or cleared — the ciphertext
        itself never appears in the changelog.
        """
        cleaned = {key: value for key, value in (values or {}).items() if value not in (None, "")}
        if cleaned == self.get_secrets():
            return
        self.secrets_encrypted = encrypt_string(json.dumps(cleaned, sort_keys=True)) if cleaned else ""
        self.secrets_version = (self.secrets_version or 0) + 1
        self.secrets_updated_at = timezone.now()


class TenantLoginDomain(ChangeLoggingMixin, SoftDeleteMixin, BaseModel):
    """One email domain claimed for a tenant's login discovery (#1258).

    Domains are stored normalized (lowercase IDNA A-label) and are unique
    across all tenants while active, so the anonymous discovery hot path
    resolves through a single indexed lookup instead of scanning JSON blobs.
    Public email provider domains and domains already claimed through
    ``ITAMBOX_TENANT_LOGIN_DOMAINS`` are rejected: the environment stays
    authoritative and a database row must never shadow an env-claimed domain.
    """

    objects = ExplicitScopeSoftDeleteManager()
    all_objects = ExplicitScopeAllObjectsManager()

    config = models.ForeignKey(
        TenantIntegrationConfig,
        on_delete=models.CASCADE,
        related_name="login_domains",
        verbose_name=_("Config"),
    )
    tenant = models.ForeignKey(
        to="organization.Tenant",
        on_delete=models.PROTECT,
        related_name="login_domains",
        verbose_name=_("Tenant"),
    )
    domain = models.CharField(max_length=255, db_index=True, verbose_name=_("Domain"))

    class Meta:
        verbose_name = _("Tenant Login Domain")
        verbose_name_plural = _("Tenant Login Domains")
        constraints = [
            models.UniqueConstraint(
                fields=["domain"],
                condition=models.Q(deleted_at__isnull=True),
                name="unique_active_tenant_login_domain",
            ),
        ]

    def __str__(self):
        return f"{self.domain} (tenant_id={self.tenant_id})"

    @classmethod
    def claimed_elsewhere(cls, domain, *, exclude_tenant_id=None, exclude_pk=None):
        """Whether an active row already claims ``domain``.

        Login-domain claims are unique globally across all tenants, so this
        lookup deliberately reads every tenant's rows: a tenant-scoped query
        would hide collisions with other tenants' claims. Callers in governed
        layers (forms/views) reach this through the model so the scoping
        decision stays in one place.
        """
        queryset = cls.objects.filter(domain=domain)
        if exclude_tenant_id is not None:
            queryset = queryset.exclude(tenant_id=exclude_tenant_id)
        if exclude_pk is not None:
            queryset = queryset.exclude(pk=exclude_pk)
        return queryset.exists()

    def clean(self):
        super().clean()
        self.domain = self._normalized_domain()
        self._validate_config()
        self._validate_environment_claim()

    def _normalized_domain(self):
        try:
            normalized = normalize_domain(self.domain)
        except ValueError as exc:
            raise ValidationError({"domain": _("Enter a valid domain name: %(error)s") % {"error": exc}}) from exc
        if normalized in PUBLIC_EMAIL_DOMAINS:
            raise ValidationError({"domain": _("Public email provider domains cannot be claimed.")})
        return normalized

    def _validate_config(self):
        if not self.config_id:
            return
        try:
            config = self.config
        except ObjectDoesNotExist as exc:
            raise ValidationError({"config": _("The referenced configuration does not exist.")}) from exc
        if config.config_type != IntegrationConfigType.LOGIN_DISCOVERY:
            raise ValidationError({"config": _("Login domains require a login discovery configuration.")})
        if self.tenant_id and config.tenant_id != self.tenant_id:
            raise ValidationError({"tenant": _("The domain must belong to the configuration's tenant.")})

    def _validate_environment_claim(self):
        mapping = getattr(settings, "ITAMBOX_TENANT_LOGIN_DOMAINS", {})
        if not isinstance(mapping, dict):
            return
        for entry in mapping.values():
            domains = entry.get("domains") if isinstance(entry, dict) else None
            if isinstance(domains, (list, tuple)) and any(
                self._matches_environment_domain(candidate) for candidate in domains
            ):
                raise ValidationError({"domain": _("This domain is already claimed via the environment.")})

    def _matches_environment_domain(self, candidate):
        try:
            return normalize_domain(candidate) == self.domain
        except ValueError:
            return False


class StandardModel(JournalingMixin, TaggableMixin, ExportableMixin, CloneableMixin, ChangeLoggingMixin, BaseModel):
    class Meta:
        abstract = True


class VaultModel(StandardModel, ImageAttachmentMixin, FileAttachmentMixin):
    class Meta:
        abstract = True


class DeletableVaultModel(VaultModel, SoftDeleteMixin):
    class Meta:
        abstract = True


class RecycleBin(models.Model):
    class Meta:
        managed = False
        default_permissions = ()
        permissions = [
            ("view_recyclebin", _("Can view Recycle Bin")),
            ("change_recyclebin", _("Can restore from Recycle Bin")),
            ("delete_recyclebin", _("Can purge from Recycle Bin")),
        ]


class PluginDiagnosticsPermission(RecycleBin):
    """Permission anchor for plugin diagnostics, which are stored in settings."""

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        proxy = True
        default_permissions = ()
        permissions = [("view_plugin_diagnostics", _("Can view plugin diagnostics"))]
