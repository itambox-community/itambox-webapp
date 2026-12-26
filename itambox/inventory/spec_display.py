"""Structured display adapter for stored ``Component.specs`` values.

Component specifications are manufacturer and catalogue data: keys that match
the shared core vocabulary are rendered exactly like an Asset Type field
(translated label, canonical unit, choice label or chips and fieldset section),
while free-form hardware attributes from plugins, imports or seed data are
humanised and rendered type-aware without an "unknown field" warning.

The adapter produces the same ``SpecPanel``/``SpecDisplayEntry`` model as the
shared ``extras.spec_display`` layer so the shared value template renders both
kinds consistently. Rendering never fails on unexpected legacy shapes: empty
values are skipped, invalid typed values use the shared invalid state and
deeper nesting falls back to compact JSON text.
"""

import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal

from django.utils.formats import number_format
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from extras.models import CustomField, CustomFieldset
from extras.services.vocabulary_translations import BASE_LABELS
from extras.spec_display import (
    KIND_BOOLEAN,
    KIND_CHIPS,
    KIND_NUMBER,
    KIND_TEXT,
    STATE_INVALID,
    TEXT_DISPLAY_LIMIT,
    SpecDisplayEntry,
    SpecGroup,
    SpecItem,
    SpecPanel,
    build_entry,
)

COLLAPSE_THRESHOLD = 16
TOOLTIP_DISPLAY_LIMIT = 300
ADDITIONAL_SPECIFICATIONS = gettext_lazy("Additional Specifications")
OTHER_GROUP = gettext_lazy("Other")

_TOKEN_SEPARATOR = re.compile(r"[_\-\s]+")
_HARDWARE_ACRONYMS = {
    "cpu": "CPU",
    "gpu": "GPU",
    "ram": "RAM",
    "vram": "VRAM",
    "ssd": "SSD",
    "hdd": "HDD",
    "nvme": "NVMe",
    "pcie": "PCIe",
    "cuda": "CUDA",
    "tdp": "TDP",
    "nic": "NIC",
    "lan": "LAN",
    "wan": "WAN",
    "mac": "MAC",
    "ip": "IP",
    "usb": "USB",
    "hdmi": "HDMI",
    "dp": "DP",
    "ecc": "ECC",
    "rgb": "RGB",
    "psu": "PSU",
    "sas": "SAS",
    "sata": "SATA",
    "m.2": "M.2",
    "ddr4": "DDR4",
    "ddr5": "DDR5",
    "gddr6": "GDDR6",
    "gddr6x": "GDDR6X",
    "gb": "GB",
    "mb": "MB",
    "tb": "TB",
    "gib": "GiB",
    "mib": "MiB",
    "tib": "TiB",
    "ghz": "GHz",
    "mhz": "MHz",
    "rpm": "RPM",
    "dpi": "DPI",
    "led": "LED",
    "oled": "OLED",
    "ips": "IPS",
    "w": "W",
    "v": "V",
    "dba": "dBA",
}


@dataclass(frozen=True)
class ComponentSpecPanel:
    """Ordered sections plus the ``> 16`` progressive-disclosure split."""

    groups: tuple[SpecGroup, ...]
    visible_groups: tuple[SpecGroup, ...]
    collapsed_groups: tuple[SpecGroup, ...]
    count: int

    def __bool__(self) -> bool:
        return self.count > 0

    @property
    def has_collapsed(self) -> bool:
        return bool(self.collapsed_groups)

    @property
    def visible_panel(self) -> SpecPanel:
        return SpecPanel(groups=self.visible_groups, further=())

    @property
    def collapsed_panel(self) -> SpecPanel:
        return SpecPanel(groups=self.collapsed_groups, further=())


def _is_empty(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


def humanize_spec_key(key: str) -> str:
    """Deterministic label for a free-form specification key."""
    tokens = [token for token in _TOKEN_SEPARATOR.split(str(key)) if token]
    if not tokens:
        return str(key)
    rendered = []
    for token in tokens:
        acronym = _HARDWARE_ACRONYMS.get(token.lower())
        if acronym is not None:
            rendered.append(acronym)
        elif token.isupper() and len(token) > 1:
            rendered.append(token)
        else:
            rendered.append(token[:1].upper() + token[1:])
    return " ".join(rendered)


def _compact_json(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return str(value)


def _format_number(value) -> tuple[str, str]:
    raw = str(value)
    if isinstance(value, int):
        return number_format(value, use_l10n=True, force_grouping=True), raw
    number = Decimal(str(value))
    if not number.is_finite():
        return raw, raw
    plain = format(number.normalize(), "f") if number != 0 else "0"
    places = len(plain.split(".")[1]) if "." in plain else 0
    return number_format(Decimal(plain), decimal_pos=places, use_l10n=True, force_grouping=True), raw


def _scalar_text(value) -> str:
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    if isinstance(value, (int, float)):
        return _format_number(value)[0]
    if isinstance(value, str):
        return value
    return _compact_json(value)


def _tooltip(raw: str) -> str:
    return Truncator(raw).chars(TOOLTIP_DISPLAY_LIMIT)


def _free_form_entry(key: str, label: str, value) -> SpecDisplayEntry:
    """Build one entry for a free-form value without an unknown-field warning."""
    if isinstance(value, bool):
        return SpecDisplayEntry(
            key=key,
            label=label,
            kind=KIND_BOOLEAN,
            flag=value,
            raw=_compact_json(value),
            label_title=key,
        )
    if isinstance(value, (int, float)):
        text, raw = _format_number(value)
        return SpecDisplayEntry(
            key=key,
            label=label,
            kind=KIND_NUMBER,
            text=text,
            raw=raw if raw != text else "",
            label_title=key,
        )
    if isinstance(value, list):
        items = tuple(
            SpecItem(
                key=_tooltip(_compact_json(item)),
                text=Truncator(_scalar_text(item)).chars(TEXT_DISPLAY_LIMIT),
            )
            for item in value
            if item not in (None, "")
        )
        return SpecDisplayEntry(
            key=key,
            label=label,
            kind=KIND_CHIPS,
            items=items,
            raw=_tooltip(_compact_json(value)),
            label_title=key,
        )
    if isinstance(value, str):
        shown = Truncator(value).chars(TEXT_DISPLAY_LIMIT)
        return SpecDisplayEntry(
            key=key,
            label=label,
            kind=KIND_TEXT,
            text=shown,
            raw=_tooltip(value) if shown != value else "",
            label_title=key,
        )
    # Defensive fallback for legacy or deeper structures: compact JSON text.
    rendered = _compact_json(value)
    return SpecDisplayEntry(
        key=key,
        label=label,
        kind=KIND_TEXT,
        text=Truncator(rendered).chars(TEXT_DISPLAY_LIMIT),
        raw=_tooltip(rendered),
        state=STATE_INVALID,
        label_title=key,
    )


def _load_core_definitions(keys) -> dict[str, CustomField]:
    if not keys:
        return {}
    queryset = (
        CustomField.objects.filter(management_kind=CustomField.MANAGEMENT_CORE, name__in=list(keys))
        .prefetch_related("choice_set__choices", "fieldset_memberships__fieldset")
        .order_by("name")
    )
    return {definition.name: definition for definition in queryset}


def _first_active_core_membership(definition: CustomField):
    memberships = list(definition.fieldset_memberships.all())
    active = [
        membership
        for membership in memberships
        if membership.fieldset.management_kind == CustomFieldset.MANAGEMENT_CORE
        and membership.fieldset.lifecycle == CustomFieldset.LIFECYCLE_ACTIVE
    ]
    if not active:
        return None
    return min(active, key=lambda membership: (membership.fieldset_id, membership.position))


def _core_layout(values: dict, definitions: dict) -> tuple[list[dict], list]:
    """Group core keys by their first active core fieldset in canonical order.

    Core fieldsets are seeded in the vocabulary section order, so primary-key
    order is the canonical section order. Sets without an active core fieldset
    are grouped last under "Other".
    """
    buckets: dict[int | None, dict] = {}
    for key in values:
        definition = definitions[key]
        membership = _first_active_core_membership(definition)
        fieldset = membership.fieldset if membership is not None else None
        bucket_key = fieldset.pk if fieldset is not None else None
        bucket = buckets.setdefault(bucket_key, {"fieldset": fieldset, "entries": []})
        bucket["entries"].append(
            (membership.position if membership is not None else 0, definition.name, key, definition)
        )
    ordered = sorted(
        buckets.values(),
        key=lambda item: item["fieldset"].pk if item["fieldset"] is not None else float("inf"),
    )
    fieldsets = [bucket["fieldset"] for bucket in ordered if bucket["fieldset"] is not None]
    return ordered, fieldsets


def _core_groups(values: dict, definitions: dict, buckets: list[dict], translator) -> list[SpecGroup]:
    labelled = any(bucket["fieldset"] is not None for bucket in buckets)
    groups = []
    for bucket in buckets:
        fieldset = bucket["fieldset"]
        label = (
            translator.fieldset_label(fieldset) if fieldset is not None else (str(OTHER_GROUP) if labelled else None)
        )
        entries = []
        for _position, _name, key, definition in sorted(bucket["entries"], key=lambda item: (item[0], item[1])):
            entry = build_entry(definition, values[key], translator=translator)
            entries.append(replace(entry, group=label))
        groups.append(SpecGroup(label=label, entries=tuple(entries)))
    return groups


def _json_text_entry(key: str, label: str, value) -> SpecDisplayEntry:
    rendered = _compact_json(value)
    return SpecDisplayEntry(
        key=key,
        label=label,
        kind=KIND_TEXT,
        text=Truncator(rendered).chars(TEXT_DISPLAY_LIMIT),
        raw=_tooltip(rendered),
        label_title=key,
    )


def _nested_groups(values: dict, core_keys: set[str]) -> list[SpecGroup]:
    groups = []
    free_keys = sorted((key for key in values if key not in core_keys), key=lambda item: (item.casefold(), item))
    for key in free_keys:
        value = values[key]
        if not isinstance(value, dict) or _is_empty(value):
            continue
        entries = []
        for nested_key in sorted(value, key=lambda item: (humanize_spec_key(item).casefold(), str(item))):
            nested_value = value[nested_key]
            if _is_empty(nested_value):
                continue
            nested_label = humanize_spec_key(nested_key)
            if isinstance(nested_value, (dict, list)):
                entries.append(_json_text_entry(str(nested_key), nested_label, nested_value))
            else:
                entries.append(_free_form_entry(str(nested_key), nested_label, nested_value))
        if entries:
            groups.append(SpecGroup(label=humanize_spec_key(key), entries=tuple(entries)))
    return groups


def _additional_entries(values: dict, core_keys: set[str]) -> tuple[SpecDisplayEntry, ...]:
    entries = []
    for key in values:
        if key in core_keys:
            continue
        value = values[key]
        if _is_empty(value) or isinstance(value, dict):
            continue
        entries.append(_free_form_entry(str(key), humanize_spec_key(key), value))
    entries.sort(key=lambda entry: (entry.label.casefold(), entry.key))
    return tuple(entries)


def _split_groups(groups: list[SpecGroup], limit: int) -> tuple[tuple[SpecGroup, ...], tuple[SpecGroup, ...]]:
    visible: list[SpecGroup] = []
    collapsed: list[SpecGroup] = []
    used = 0
    for group in groups:
        if used >= limit:
            collapsed.append(group)
            continue
        remaining = limit - used
        if len(group.entries) <= remaining:
            visible.append(group)
            used += len(group.entries)
            continue
        visible.append(SpecGroup(label=group.label, entries=group.entries[:remaining]))
        collapsed.append(SpecGroup(label=None, entries=group.entries[remaining:]))
        used = limit
    return tuple(visible), tuple(collapsed)


def build_component_spec_panel(
    specs, *, translator=BASE_LABELS, visible_limit: int = COLLAPSE_THRESHOLD
) -> ComponentSpecPanel:
    """Render one component's stored specifications into ordered sections."""
    values = {str(key): value for key, value in specs.items()} if isinstance(specs, dict) else {}
    keys = [key for key in values if key]
    definitions = _load_core_definitions(keys)
    core_values = {key: value for key, value in values.items() if key in definitions and not _is_empty(value)}
    buckets, fieldsets = _core_layout(core_values, definitions)
    translator.load(fields=list(definitions.values()), fieldsets=fieldsets)
    core_keys = set(core_values)
    groups = list(_core_groups(core_values, definitions, buckets, translator))
    groups.extend(_nested_groups(values, core_keys))
    additional = _additional_entries(values, core_keys)
    if additional:
        label = str(ADDITIONAL_SPECIFICATIONS) if groups else None
        groups.append(SpecGroup(label=label, entries=additional))
    count = sum(len(group.entries) for group in groups)
    visible, collapsed = _split_groups(groups, visible_limit)
    return ComponentSpecPanel(groups=tuple(groups), visible_groups=visible, collapsed_groups=collapsed, count=count)
