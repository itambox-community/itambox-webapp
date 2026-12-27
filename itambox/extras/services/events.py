"""Event and EventRule orchestration owned by the extras domain.

Everything that constructs or queries ``Event``, ``EventRule``,
``WebhookDelivery``, ``WebhookEndpoint`` or the condition helpers lives here.
The reusable delivery contracts and transports stay in ``core.events``.
"""

import logging
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import OperationalError, ProgrammingError, connection, transaction
from django.db.models import Q
from django.urls import NoReverseMatch
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_q.tasks import async_task

from core.context import get_current_request_id, get_current_user
from core.crypto import encrypt_string
from core.models import ChangeLoggingMixin, Notification
from core.tenant_scope import tenant_notification_recipients
from extras.models import Event, EventRule, WebhookDelivery, WebhookEndpoint
from extras.services.event_catalog import (
    evaluate_document,
    extract_predicate_values,
    is_empty_conditions,
    is_versioned_conditions,
    needs_fact_capture,
    version1_document_is_valid,
)
from extras.services.event_snapshots import (
    PAYLOAD_FORMAT_AUTO,
    PAYLOAD_PROFILE_METADATA,
    build_event_snapshot,
    endpoint_payload_format,
    endpoint_payload_profile,
    endpoint_requires_snapshot,
)
from extras.tasks.webhooks import WEBHOOK_TASK_PATH, WebhookDeliveryAssertions

logger = logging.getLogger(__name__)


def _resolve_instance_tenant_id(instance):
    """Resolve the tenant that owns ``instance`` so event rules are matched against the
    object's OWN tenant rather than the ambient tenant contextvar.

    The contextvar is unset in system contexts (management commands, the django-q worker
    after a ``TaskContext`` exits, the shell). There the tenant-scoping manager fails *open*
    (``filter_by_tenant`` returns the unscoped queryset), so matching rules by the contextvar
    would fire EVERY tenant's rules for the object's ContentType — a cross-tenant dispatch
    (foreign webhooks/notifications about another tenant's object). Resolving the tenant from
    the instance itself closes that regardless of context. Returns the tenant pk, or ``None``
    for a tenant-less/global object (in which case only global ``tenant=None`` rules fire).
    """
    tenant_id = getattr(instance, "tenant_id", None)
    if tenant_id is not None:
        return tenant_id
    # Models that derive their tenant through a relation (assignments/stock) declare a
    # ``tenant_lookup`` ORM path (e.g. 'asset__tenant'); walk it to the owning tenant.
    # Fall back to ``changelog_tenant_lookup`` (used by models such as AssetAudit that
    # only declare the changelog attribute) so their events match tenant EventRules.
    lookup = getattr(type(instance), "tenant_lookup", None) or getattr(type(instance), "changelog_tenant_lookup", None)
    if lookup:
        obj = instance
        for part in lookup.split("__"):
            obj = getattr(obj, part, None)
            if obj is None:
                return None
        return getattr(obj, "pk", None)
    return None


_RULE_INDEX_CACHE_KEY = "extras:event_rule_index:v1"
_RULE_INDEX_GENERATION_KEY = "extras:event_rule_index:generation:v1"
# Marker for index entries whose matching needs event-owned facts (conditional rules).
_RULE_FACTS_MARKER = "facts"
# Marker for index entries whose delivery target renders a curated object snapshot.
_RULE_SNAPSHOT_MARKER = "snapshot"
_FACT_CAPTURE_MARKERS = frozenset({_RULE_FACTS_MARKER, _RULE_SNAPSHOT_MARKER})
# Short by design: if a cache outage swallows both the generation bump and the
# delete, an old payload becomes readable again after recovery and is bounded here.
_RULE_INDEX_TTL = 60


def _actionable(rule):
    """Whether a rule can ever act: the same gates ``_eligible_rules`` applies per event."""
    if rule.action_type not in (EventRule.ACTION_WEBHOOK, EventRule.ACTION_NOTIFICATION):
        return False
    conditions = rule.conditions
    if is_empty_conditions(conditions):
        return True
    return is_versioned_conditions(conditions) and version1_document_is_valid(conditions, rule.model)


def _webhook_payload_columns_ready():
    """Which optional WebhookEndpoint payload columns the live schema has.

    Data migrations in other apps run seed ``save()`` calls while the extras
    schema is still being built, and migration rollback tests unapply the
    schema in-process; signals then trigger an index rebuild while
    ``0010_webhook_payload_snapshots`` / ``0011_webhook_payload_formats`` are
    not applied. In that window the columns do not exist, so the index must
    not select them. Checking the live schema on each rebuild (not per event)
    keeps rollback safe; the cached index makes this a cold-path query only.
    """
    try:
        with connection.cursor() as cursor:
            columns = {
                column.name
                for column in connection.introspection.get_table_description(cursor, WebhookEndpoint._meta.db_table)
            }
    except (ProgrammingError, OperationalError):
        return frozenset()
    return frozenset({"payload_profile", "payload_format"}) & columns


def _webhook_profile_column_ready():
    """Whether the current WebhookEndpoint table has the 0010 profile column."""
    return "payload_profile" in _webhook_payload_columns_ready()


def _build_rule_index():
    """Return index tuples for every actionable live rule.

    Three-tuples ``(content_type_id, tenant_id, action)`` keep the existing
    eligibility contract. Four-tuples with ``_RULE_FACTS_MARKER`` mark actions
    whose rules need event facts captured at emission time, and
    ``_RULE_SNAPSHOT_MARKER`` marks actions whose rule target needs a curated
    object snapshot.
    """
    index = set()
    columns_ready = _webhook_payload_columns_ready()
    # unscoped: the index spans every tenant by design; it is keyed by tenant and never read ambiently
    rules = EventRule._base_manager.filter(enabled=True, deleted_at__isnull=True)
    webhook_only = ["webhook_id"]
    if "payload_profile" in columns_ready:
        webhook_only.append("webhook__payload_profile")
    if "payload_format" in columns_ready:
        webhook_only.append("webhook__payload_format")
    if len(webhook_only) > 1:
        rules = rules.select_related("model", "webhook").only(
            "model_id",
            "tenant_id",
            "events",
            "action_type",
            "conditions",
            *webhook_only,
            "model__app_label",
            "model__model",
        )
    else:
        rules = rules.select_related("model").only(
            "model_id",
            "tenant_id",
            "events",
            "action_type",
            "conditions",
            "model__app_label",
            "model__model",
        )
    for rule in rules:
        if not _actionable(rule):
            continue
        needs_facts = needs_fact_capture(rule.conditions)
        # The snapshot decision reads the endpoint's payload columns; while
        # either column is missing (rollback window) the index must not touch
        # it, so snapshot capture pauses rather than crashing the signal.
        needs_snapshot = (
            len(columns_ready) == 2
            and rule.action_type == EventRule.ACTION_WEBHOOK
            and endpoint_requires_snapshot(rule.webhook)
        )
        for action in rule.events or []:
            index.add((rule.model_id, rule.tenant_id, action))
            if needs_facts:
                index.add((rule.model_id, rule.tenant_id, action, _RULE_FACTS_MARKER))
            if needs_snapshot:
                index.add((rule.model_id, rule.tenant_id, action, _RULE_SNAPSHOT_MARKER))
    return frozenset(index)


def has_fact_capture_rules(content_type_id, tenant_id, action):
    """Whether any active conditional or snapshot rule needs facts for this event key."""
    index = _rule_index()
    for marker in _FACT_CAPTURE_MARKERS:
        if (content_type_id, tenant_id, action, marker) in index or (
            content_type_id,
            None,
            action,
            marker,
        ) in index:
            return True
    return False


def has_snapshot_rules(content_type_id, tenant_id, action):
    """Whether any active rule targeting a snapshot/chat endpoint matches this event key."""
    index = _rule_index()
    return (content_type_id, tenant_id, action, _RULE_SNAPSHOT_MARKER) in index or (
        content_type_id,
        None,
        action,
        _RULE_SNAPSHOT_MARKER,
    ) in index


def has_any_fact_capture_rules(content_type_id):
    """Whether the cached index contains any conditional or snapshot rule for this content type."""
    return any(
        len(entry) == 4 and entry[0] == content_type_id and entry[3] in _FACT_CAPTURE_MARKERS for entry in _rule_index()
    )


def capture_prior_predicate_values(sender, object_id):
    """Extract allowlisted predicate values from the persisted pre-save row."""
    # unscoped: transition capture reads the prior row by pk before the write commits.
    prior = sender._base_manager.filter(pk=object_id).first()
    if prior is None:
        return None
    return extract_predicate_values(prior)


def _rule_index_generation():
    try:
        return cache.get(_RULE_INDEX_GENERATION_KEY, 0) or 0
    # broad except: availability-tradeoff: an unavailable generation counter means "assume fresh"
    except Exception:
        return 0


def _bump_rule_index_generation():
    try:
        if not cache.add(_RULE_INDEX_GENERATION_KEY, 1):
            cache.incr(_RULE_INDEX_GENERATION_KEY)
    # broad except: availability-tradeoff: the deleted index cannot be trusted anyway
    except Exception:
        pass


def _store_rule_index(index, generation=None):
    try:
        if generation is None:
            generation = _rule_index_generation()
        cache.set(_RULE_INDEX_CACHE_KEY, (generation, index), timeout=_RULE_INDEX_TTL)
    # broad except: availability-tradeoff: an unwritable cache only costs one query per transaction
    except Exception:
        logger.warning("Could not cache the event rule index")


def _cached_rule_index():
    try:
        payload = cache.get(_RULE_INDEX_CACHE_KEY)
    # broad except: availability-tradeoff: a cache outage falls back to reading the rules from the database
    except Exception:
        return None
    if payload is None:
        return None
    if not isinstance(payload, tuple) or len(payload) != 2:
        # Unversioned payloads cannot be checked against invalidations; rebuild.
        return None
    generation, index = payload
    if generation != _rule_index_generation():
        # An invalidation happened after this snapshot was written; reject it.
        return None
    return index


def _pending_callback(conn, callback):
    return any(callback in entry if isinstance(entry, tuple) else entry is callback for entry in conn.run_on_commit)


def _transaction_memo(conn):
    memo = getattr(conn, "_event_rule_index_memo", None)
    publisher = getattr(conn, "_event_rule_index_publisher", None)
    if memo is not None and publisher is not None and _pending_callback(conn, publisher):
        return memo
    return None


def _memoize_cache_hit(conn, cached):
    def _clear_memo_after_transaction():
        if getattr(conn, "_event_rule_index_memo", None) is cached:
            conn._event_rule_index_memo = None
            conn._event_rule_index_publisher = None

    conn._event_rule_index_memo = cached
    conn._event_rule_index_publisher = _clear_memo_after_transaction
    transaction.on_commit(_clear_memo_after_transaction)


def _publish_rule_index(conn, marker):
    """Rebuild from committed data and publish it for the current generation."""
    if getattr(conn, "_event_rule_index_marker", None) is not marker:
        return
    try:
        generation = _rule_index_generation()
        committed = _build_rule_index()
        if _rule_index_generation() != generation:
            # An invalidation raced the rebuild; capture the newer view.
            generation = _rule_index_generation()
            committed = _build_rule_index()
        cache.set(_RULE_INDEX_CACHE_KEY, (generation, committed), timeout=_RULE_INDEX_TTL)
    # broad except: availability-tradeoff: an unwritable cache only costs one query per transaction
    except Exception:
        logger.warning("Could not cache the event rule index")
    conn._event_rule_index_memo = None
    conn._event_rule_index_marker = None
    conn._event_rule_index_publisher = None


def _schedule_publish(conn, index):
    marker = object()
    conn._event_rule_index_memo = index
    conn._event_rule_index_invalidated = False
    conn._event_rule_index_marker = marker
    publisher = partial(_publish_rule_index, conn, marker)
    conn._event_rule_index_publisher = publisher
    transaction.on_commit(publisher)


def _rule_index():
    conn = connection
    if conn.in_atomic_block:
        # Transaction-local memo first: after a rule write in this transaction the
        # shared cache can only hold another process's pre-write view.
        memo = _transaction_memo(conn)
        if memo is not None:
            return memo

        if not getattr(conn, "_event_rule_index_invalidated", False):
            cached = _cached_rule_index()
            if cached is not None:
                _memoize_cache_hit(conn, cached)
                return cached

        index = _build_rule_index()
        _schedule_publish(conn, index)
        return index

    cached = _cached_rule_index()
    if cached is not None:
        return cached
    generation = _rule_index_generation()
    index = _build_rule_index()
    if _rule_index_generation() != generation:
        # An invalidation raced the rebuild; never tag an old snapshot as current.
        generation = _rule_index_generation()
        index = _build_rule_index()
    _store_rule_index(index, generation)
    return index


def invalidate_rule_index():
    """Drop the cached index and any transaction-local view (EventRule writes)."""
    _bump_rule_index_generation()
    try:
        cache.delete(_RULE_INDEX_CACHE_KEY)
    # broad except: availability-tradeoff: the short TTL bounds staleness if the cache is unreachable
    except Exception:
        logger.warning("Could not invalidate the event rule index")
    conn = connection
    conn._event_rule_index_memo = None
    conn._event_rule_index_marker = None
    conn._event_rule_index_publisher = None
    conn._event_rule_index_invalidated = True


def has_eligible_rules(content_type_id, tenant_id, action):
    """Whether any rule could act on this (model, tenant, action): tenant-owned or global."""
    index = _rule_index()
    return (content_type_id, tenant_id, action) in index or (content_type_id, None, action) in index


EVENT_MAX_ATTEMPTS = 10
EVENT_MAX_AGE = timedelta(hours=24)
EVENT_CLAIM_BATCH = 100
EVENT_BACKOFF_BASE_SECONDS = 30
EVENT_BACKOFF_CAP_SECONDS = 3600
EVENT_PROCESS_TASK_PATH = "extras.tasks.events.process_event_task"


class EventOutsideTransactionError(RuntimeError):
    """Raised when an outbox event is emitted outside the business transaction."""


def event_backoff_seconds(attempts):
    """Exponential backoff before the next processing attempt."""
    return min(EVENT_BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0)), EVENT_BACKOFF_CAP_SECONDS)


def _publish_hint(event_id):
    """Best-effort post-commit hint; the coordinator recovers a lost one."""
    try:
        async_task(EVENT_PROCESS_TASK_PATH, event_id)
    # broad except: availability-tradeoff: a lost hint is recovered by the coordinator
    except Exception as error:
        logger.warning(
            "operation=events.hint disposition=lost event_id=%s error_class=%s", event_id, type(error).__name__
        )


def dispatch_event(sender, instance, action, created=None, *, object_id=None):
    """Write the outbox ``Event`` row inside the business transaction.

    No row is written unless at least one eligible rule exists for the model, the
    object's own tenant and the action (E2). The row is the durable commitment;
    rules are evaluated after commit by ``process_event``. Emission outside a
    transaction is rejected, and a failed insert propagates (E7: fail closed).
    """
    if not connection.in_atomic_block:
        raise EventOutsideTransactionError("Events must be emitted inside the business transaction.")

    if not issubclass(sender, ChangeLoggingMixin):
        return

    ct = ContentType.objects.get_for_model(sender)
    event_object_id = instance.pk if object_id is None else object_id
    if event_object_id is None:
        logger.error("Skipping event with missing object id for %s:%s", sender.__name__, action)
        return

    instance_tenant_id = _resolve_instance_tenant_id(instance)
    if not has_eligible_rules(ct.pk, instance_tenant_id, action):
        return

    needs_snapshot = has_snapshot_rules(ct.pk, instance_tenant_id, action)
    facts = {}
    if needs_snapshot or has_fact_capture_rules(ct.pk, instance_tenant_id, action):
        facts = _build_event_facts(instance, action)
    snapshot = {}
    if needs_snapshot:
        snapshot = build_event_snapshot(
            instance,
            changes=facts.get("changes") if isinstance(facts, dict) else None,
            object_id=event_object_id,
        )

    event = Event.objects.create(
        model=ct,
        object_id=event_object_id,
        action=action,
        data={
            "app_label": ct.app_label,
            "model_name": ct.model,
            "tenant_scope": "global" if instance_tenant_id is None else "tenant",
        },
        facts=facts,
        snapshot=snapshot,
        tenant_id=instance_tenant_id,
        actor_id=getattr(get_current_user(), "pk", None),
    )
    transaction.on_commit(lambda: _publish_hint(event.pk), robust=True)
    return event


_TRANSITION_ACTIONS = frozenset({"update", "checkin"})


def _build_event_facts(instance, action):
    """Build compact, allowlisted facts (current values and update transitions)."""
    values = extract_predicate_values(instance)
    changes = {}
    if action in _TRANSITION_ACTIONS:
        previous = getattr(instance, "_presave_fact_values", None)
        if isinstance(previous, dict):
            for field_name, current in values.items():
                if field_name in previous:
                    changes[field_name] = {"from": previous[field_name], "to": current}
    return {"values": values, "changes": changes}


def _record_failure(event_pk, error):
    """Count a failed processing attempt; back off or dead-letter the event."""
    now = timezone.now()
    with transaction.atomic():
        # unscoped: outbox bookkeeping by pk in the worker, which has no ambient scope
        event = (
            Event._base_manager.select_for_update(of=("self",)).filter(pk=event_pk, status=Event.STATUS_PENDING).first()
        )
        if event is None:
            return
        event.attempts += 1
        event.last_error_class = type(error).__name__[:64]
        if event.attempts >= EVENT_MAX_ATTEMPTS or now - event.timestamp >= EVENT_MAX_AGE:
            event.status = Event.STATUS_DEAD
            event.save(update_fields=["attempts", "last_error_class", "status"])
            logger.error("operation=events.process disposition=dead event_id=%s attempts=%s", event_pk, event.attempts)
            return
        event.available_at = now + timedelta(seconds=event_backoff_seconds(event.attempts))
        event.save(update_fields=["attempts", "last_error_class", "available_at"])


def _event_declares_global(event):
    """Whether the emitter recorded this event as global at creation time.

    Durable provenance is required for tenantless events: the current row cannot
    prove that a row which is now missing or tenant-less was global when the
    event fired. Legacy rows are stamped by migration 0007.
    """
    data = event.data if isinstance(event.data, dict) else {}
    return data.get("tenant_scope") == "global"


def _resolved_event_tenant(event):
    """Resolve the tenant of an event's referenced object for the live fail-closed guard.

    Returns a tenant pk, ``_GLOBAL_EVENT`` only when the event itself declares a
    global scope, or ``None`` for anything ambiguous. A tenantless row or a
    deleted row cannot prove its scope after the fact, so unmarked events fail
    closed instead of running global rules under an assumed tenant.
    """
    model = event.model.model_class()
    if model is None:
        return None

    fields = {field.name for field in model._meta.fields}
    lookup = getattr(model, "tenant_lookup", None) or getattr(model, "changelog_tenant_lookup", None)
    if "tenant" not in fields and not lookup:
        # No tenant anchor at all: the model contract is proof enough.
        return _GLOBAL_EVENT

    # Soft-deleted rows still carry the tenant; the default manager would hide them.
    instance = model._base_manager.filter(pk=event.object_id).first()  # unscoped: resolve tenant across soft delete
    if instance is None:
        return _GLOBAL_EVENT if _event_declares_global(event) else None

    tenant_id = getattr(instance, "tenant_id", None)
    if tenant_id is not None:
        return _resolve_instance_tenant_id(instance)
    if lookup:
        resolved = _resolve_instance_tenant_id(instance)
        if resolved is not None:
            return resolved
    return _GLOBAL_EVENT if _event_declares_global(event) else None


_GLOBAL_EVENT = object()


def process_event(event_id):
    """Process one due pending event; returns True when it reached ``processed``."""
    try:
        with transaction.atomic():
            # unscoped: outbox claim by pk in the worker, which has no ambient scope
            event = (
                Event._base_manager.select_for_update(of=("self",), skip_locked=True)
                .select_related("model")
                .filter(pk=event_id, status=Event.STATUS_PENDING, available_at__lte=timezone.now())
                .first()
            )
            if event is None:
                return False
            if event.tenant_id is None:
                # A tenant-anchored model with no tenant is an unresolved legacy
                # row (#1102): repair it, or fail closed instead of running the
                # global rules under the wrong (absent) tenant context.
                resolved = _resolved_event_tenant(event)
                if resolved is None:
                    event.status = Event.STATUS_DEAD
                    event.last_error_class = "outbox.backfill_unassigned"
                    event.save(update_fields=["status", "last_error_class"])
                    logger.error("operation=events.process disposition=dead_unassigned event_id=%s", event_id)
                    return False
                if resolved is not _GLOBAL_EVENT:
                    event.tenant_id = resolved
                    event.save(update_fields=["tenant_id"])
            process_event_rules(event)
            return True
    # broad except: task-isolation: a failed attempt is counted, backed off and retried by the coordinator
    except Exception as error:
        logger.error(
            "operation=events.process disposition=retry event_id=%s error_class=%s", event_id, type(error).__name__
        )
        _record_failure(event_id, error)
        return False


def recover_pending_events(limit=EVENT_CLAIM_BATCH):
    """Coordinator: process due pending events whose hint or worker was lost."""
    # unscoped: the coordinator spans every tenant by design
    due = list(
        Event._base_manager.filter(status=Event.STATUS_PENDING, available_at__lte=timezone.now())
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    processed = sum(1 for pk in due if process_event(pk))
    return {"due": len(due), "processed": processed}


def _eligible_rules(event, instance_tenant_id):
    """Rules that may act on this event: enabled, live, tenant-or-global, subscribed.

    Rules are scoped to the triggering object's OWN tenant (plus global ``tenant=None``
    rules), read through the unscoped ``_base_manager`` so the result NEVER depends on the
    ambient tenant contextvar (which fails open in system contexts). See
    ``_resolve_instance_tenant_id``.
    """
    # unscoped: rule matching must not depend on the emitting request's ambient tenant; tenant filtered explicitly
    rules = (
        EventRule._base_manager.filter(
            model=event.model,
            enabled=True,
            deleted_at__isnull=True,
        )
        .filter(Q(tenant_id=instance_tenant_id) | Q(tenant__isnull=True))
        .select_related("webhook", "tenant")
    )

    for rule in rules:
        if event.action not in (rule.events or []):
            continue

        if rule.conditions_withdrawn:
            logger.info(
                "Skipping event rule pk=%s tenant=%s: conditions withdrawn for 1.0",
                rule.pk,
                rule.tenant_id,
            )
            continue

        tenant_slug = getattr(rule.tenant, "slug", None) if rule.tenant_id else None
        if not _check_conditions(rule.conditions, event, rule_tenant_id=rule.tenant_id, tenant_slug=tenant_slug):
            continue

        yield rule


def process_event_rules(event, instance_tenant_id=None):
    """Serialize one terminal evaluation of every eligible rule for an event.

    The event row is locked for the complete rule-attempt transaction. Concurrent
    dispatchers therefore serialize before reading ``processed``; all database
    side effects and the terminal flag commit together. Queue dispatches registered
    by rule actions remain ``transaction.on_commit`` callbacks. Durable pending
    webhook rows are recovered by the periodic coordinator if publication fails.

    Each eligible rule gets one database attempt; a rule action that raises is
    caught, reported with identifiers only, and terminal for that rule on this
    event. Once every eligible rule has reached a terminal attempt — including
    the case where none was eligible — the event is marked processed. External
    webhook delivery remains at-least-once: consumers deduplicate by the stable
    event and delivery identities.
    """
    if event.pk is None:
        return

    with transaction.atomic():
        # unscoped: event row lock by pk in the worker, which has no ambient scope
        locked_event = Event._base_manager.select_for_update(of=("self",)).get(pk=event.pk)
        if locked_event.status != Event.STATUS_PENDING:
            return
        if instance_tenant_id is None:
            instance_tenant_id = locked_event.tenant_id

        for rule in _eligible_rules(locked_event, instance_tenant_id):
            # Per-rule isolation: one rule's action raising must not abort the remaining
            # rules for this event. Only identifiers and the exception class may be logged
            # on this boundary — action config, event data, endpoints and secrets must not.
            try:
                # A per-rule savepoint keeps database errors terminal for this
                # rule without poisoning the outer event-lock transaction or
                # preventing later eligible rules from being attempted.
                with transaction.atomic():
                    _execute_event_action(rule, locked_event, instance_tenant_id)
            # broad except: task-isolation: one failing rule must not prevent other eligible rules
            except Exception as error:
                logger.error(
                    "operation=events.rule_action disposition=terminal event_id=%s rule_id=%s error_class=%s",
                    locked_event.pk,
                    rule.pk,
                    type(error).__name__,
                )
                locked_event.rule_errors += 1
                # Keep the terminal failure diagnosable after the event is marked
                # processed; only the exception class is recorded, never its text.
                locked_event.last_error_class = type(error).__name__[:64]

        locked_event.status = Event.STATUS_PROCESSED
        locked_event.processed_at = timezone.now()
        locked_event.save(update_fields=["status", "processed_at", "rule_errors", "last_error_class"])


def _check_conditions(conditions, event, *, rule_tenant_id=None, tenant_slug=None):
    """Fail-closed evaluation of optional JSON conditions over recorded event facts.

    Empty payloads (``None``, ``{}``, or historical empty ``rules`` structures)
    remain unconditional. Legacy authored conditions without ``"version": 1``
    are withdrawn and never match. Version 1 documents are pure in-memory
    predicates over ``event.facts``; an invalid document, missing facts, or an
    out-of-scope tenant predicate returns ``False``.
    """
    if is_empty_conditions(conditions):
        return True
    if not isinstance(conditions, dict) or not is_versioned_conditions(conditions):
        return False
    if event is None:
        return False
    return evaluate_document(
        conditions,
        getattr(event, "facts", None) or {},
        model=getattr(event, "model", None),
        tenant_id=rule_tenant_id,
        tenant_slug=tenant_slug,
    )


def _execute_event_action(rule, event, instance_tenant_id=None):
    """Execute the action specified by an event rule."""

    if rule.action_type == EventRule.ACTION_WEBHOOK:
        _send_webhook(rule, event, instance_tenant_id)
    elif rule.action_type == EventRule.ACTION_NOTIFICATION:
        _send_notification(rule, event, instance_tenant_id)
    # 'script' action_type was removed; existing rows are silently skipped.
    # Scripts may return as a proper plugin hook post-1.0.


def _send_webhook(rule, event, instance_tenant_id=None):
    """Create the durable delivery row for the rule and enqueue its dispatch.

    The exact rule provenance and target configuration are snapshotted before
    enqueue. The task receives identity assertions only, so later rule or
    endpoint mutation cannot redirect the delivery and sensitive target state
    never enters a django-q package or retry schedule.
    """

    target = _event_rule_target_snapshot(rule, instance_tenant_id)
    if target is None:
        return

    # unscoped: delivery rows are created by the worker, which has no ambient scope
    delivery = WebhookDelivery._base_manager.create(
        tenant_id=instance_tenant_id,
        endpoint=rule.webhook,
        event=event,
        payload_timestamp=event.timestamp,
        delivery_id=str(uuid4()),
        status=WebhookDelivery.STATUS_PENDING,
        **target,
    )
    _enqueue_delivery(delivery)


def _encrypted_target_secret(secret):
    """Return an encrypted target snapshot without putting plaintext in a task."""
    if not isinstance(secret, str):
        raise ValueError("Webhook secrets must be strings.")
    if not secret or secret.startswith("enc$"):
        return secret
    return encrypt_string(secret)


def _legacy_retry_policy(url, tenant_id):
    """Resolve the historical same-URL retry policy once, at row creation."""
    # unscoped: endpoint lookup by URL in the worker, which has no ambient scope
    matches = WebhookEndpoint._base_manager.filter(url=url, enabled=True, deleted_at__isnull=True)
    if tenant_id is None:
        match = matches.filter(tenant__isnull=True).order_by("pk").first()
    else:
        match = matches.filter(tenant_id=tenant_id).order_by("pk").first()
        if match is None:
            match = matches.filter(tenant__isnull=True).order_by("pk").first()
    if match is None:
        return 3, 60
    return match.retry_count, match.retry_backoff


def _event_rule_target_snapshot(rule, instance_tenant_id):
    """Return immutable target fields for the delivery created by ``rule``."""
    endpoint = rule.webhook
    if endpoint is not None:
        if (
            not endpoint.enabled
            or endpoint.deleted_at is not None
            or (endpoint.tenant_id is not None and endpoint.tenant_id != instance_tenant_id)
        ):
            return None
        url = endpoint.url
        method = endpoint.http_method or WebhookEndpoint.HTTP_POST
        headers = endpoint.headers or {}
        secret = endpoint.secret
        target_enabled = endpoint.enabled
        target_tenant_id = endpoint.tenant_id
        retry_count = endpoint.retry_count
        retry_backoff = endpoint.retry_backoff
        payload_profile = endpoint_payload_profile(endpoint)
        payload_format = endpoint_payload_format(endpoint)
    else:
        config = rule.action_config or {}
        url = config.get("url")
        method = config.get("method") or WebhookEndpoint.HTTP_POST
        headers = config.get("headers") or {}
        secret = config.get("secret", "")
        target_enabled = True
        target_tenant_id = None
        if not url:
            return None
        retry_count, retry_backoff = _legacy_retry_policy(url, instance_tenant_id)
        # Legacy URL-only targets have no endpoint configuration; they always use
        # the metadata-only 1.x payload and keep the historical host-based
        # format detection at send time.
        payload_profile = PAYLOAD_PROFILE_METADATA
        payload_format = PAYLOAD_FORMAT_AUTO

    if not isinstance(url, str) or not isinstance(method, str) or not isinstance(headers, dict):
        return None
    return {
        "event_rule_id": rule.pk,
        "target_url": url,
        "target_http_method": method.upper(),
        "target_headers": dict(headers),
        "target_secret": _encrypted_target_secret(secret),
        "target_enabled": target_enabled,
        "target_tenant_id": target_tenant_id,
        "target_retry_count": retry_count,
        "target_retry_backoff": retry_backoff,
        "target_payload_profile": payload_profile,
        "target_payload_format": payload_format,
    }


def _delivery_assertions(delivery):
    """Package the durable identity of ``delivery`` for the worker."""
    return WebhookDeliveryAssertions(
        delivery_pk=delivery.pk,
        delivery_id=UUID(str(delivery.delivery_id)),
        webhook_endpoint_id=delivery.endpoint_id,
        event_id=delivery.event_id,
        tenant_id=delivery.tenant_id,
        test_send=delivery.test_send,
    )


def _enqueue_delivery(delivery, *, actor_id=None, request_id=None):
    """Enqueue the webhook worker for an already-persisted delivery row."""
    if actor_id is None:
        actor_id = getattr(get_current_user(), "pk", None)
    if request_id is None:
        request_id = str(get_current_request_id()) if get_current_request_id() is not None else None
    assertions = _delivery_assertions(delivery)
    task_kwargs = {"actor_id": actor_id, "request_id": request_id}
    if getattr(settings, "Q_CLUSTER", {}).get("sync", False):
        async_task(WEBHOOK_TASK_PATH, assertions, **task_kwargs)
    else:
        transaction.on_commit(lambda: async_task(WEBHOOK_TASK_PATH, assertions, **task_kwargs))


def _render_template(template, event):
    """Render an admin-supplied notification template.

    Preserves the historical ``{event.action}`` / ``{event.model.model}`` /
    ``{data[...]}`` placeholder syntax, but binds ``event`` to a sanitized
    namespace of plain scalars instead of the live ORM instance. ``str.format``
    permits attribute/index traversal of its arguments (e.g.
    ``{event.save.__func__.__globals__[...]}``), so handing it the ORM object is
    an information-disclosure vector for anyone who can edit a rule's
    ``action_config``. A nested SimpleNamespace of strings has no such gadget.
    """
    if not template:
        return template

    safe_event = SimpleNamespace(
        action=str(event.action),
        object_id=str(event.object_id),
        model=SimpleNamespace(
            model=str(event.model.model),
            app_label=str(event.model.app_label),
        ),
        data=event.data,
    )
    try:
        return template.format(event=safe_event, data=event.data)
    except (KeyError, ValueError, IndexError, AttributeError):
        return template


def _send_notification(rule, event, instance_tenant_id=None):
    """Create an in-app notification based on the rule's action_config."""

    config = rule.action_config or {}
    level = config.get("level", "info")
    subject = config.get(
        "subject",
        _("Event: %(action)s on %(model)s")
        % {
            "action": event.action,
            "model": event.model.model,
        },
    )
    body = config.get("body", str(event.data))

    # Render against a sanitized namespace (see _render_template) so an
    # attacker-editable action_config can't traverse a live ORM object.
    subject = _render_template(subject, event)
    body = _render_template(body, event)

    target_url = ""
    try:
        model_class = event.model.model_class()
        if model_class and hasattr(model_class, "get_absolute_url"):
            instance = model_class.objects.filter(pk=event.object_id).first()
            if instance:
                target_url = instance.get_absolute_url()
    except (NoReverseMatch, ValueError):
        # An object id the model cannot parse, or a model without a routable detail
        # view, leaves the notification without a link rather than failing the dispatch.
        target_url = ""

    # The row's tenant is the rule's tenant, or, for a system-wide rule, the tenant that owns the
    # triggering object. A system-wide rule on an object without a single tenant reaches superusers
    # only, as a ``global`` row. Never a user=None broadcast (issue #1090).
    tenant_id = rule.tenant_id or instance_tenant_id
    if tenant_id:
        # unscoped: the worker has no ambient tenant; the id comes from the rule or the event's own object
        tenant = (
            apps.get_model("organization", "Tenant")._base_manager.filter(pk=tenant_id, deleted_at__isnull=True).first()
        )
        users = tenant_notification_recipients(tenant) if tenant else []
        kind = Notification.KIND_TENANT
    else:
        users = list(get_user_model().objects.filter(is_superuser=True, is_active=True))
        kind = Notification.KIND_GLOBAL
    Notification.objects.bulk_create(
        [
            Notification(
                user=u,
                subject=subject,
                message=body,
                level=level,
                target_url=target_url,
                kind=kind,
                tenant_id=tenant_id,
            )
            for u in users
        ]
    )
