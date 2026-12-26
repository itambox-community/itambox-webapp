"""Compatibility re-exports for the shared specification display layer.

The type-aware display builders and value model live in
:mod:`extras.spec_display` so Assets and Inventory share one vocabulary-aware
renderer. Existing imports from ``assets.spec_display`` keep resolving to the
same objects.
"""

from extras.spec_display import (
    KIND_BOOLEAN,
    KIND_CHIPS,
    KIND_CHOICE,
    KIND_DATE,
    KIND_NUMBER,
    KIND_TEXT,
    KIND_UNKNOWN,
    PLACEHOLDER,
    STATE_DEPRECATED,
    STATE_HISTORICAL,
    STATE_INVALID,
    STATE_OK,
    STATE_UNKNOWN_FIELD,
    STATE_UNKNOWN_VALUE,
    TEXT_DISPLAY_LIMIT,
    SpecDisplayEntry,
    SpecGroup,
    SpecItem,
    SpecPanel,
    build_entry,
    build_further_values,
    build_spec_groups,
    build_spec_panel,
    fieldset_group_labels,
)

__all__ = [
    "KIND_BOOLEAN",
    "KIND_CHIPS",
    "KIND_CHOICE",
    "KIND_DATE",
    "KIND_NUMBER",
    "KIND_TEXT",
    "KIND_UNKNOWN",
    "PLACEHOLDER",
    "STATE_DEPRECATED",
    "STATE_HISTORICAL",
    "STATE_INVALID",
    "STATE_OK",
    "STATE_UNKNOWN_FIELD",
    "STATE_UNKNOWN_VALUE",
    "TEXT_DISPLAY_LIMIT",
    "SpecDisplayEntry",
    "SpecGroup",
    "SpecItem",
    "SpecPanel",
    "build_entry",
    "build_further_values",
    "build_spec_groups",
    "build_spec_panel",
    "fieldset_group_labels",
]
