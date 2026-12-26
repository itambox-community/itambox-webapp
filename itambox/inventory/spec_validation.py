"""Structural validation for the stored ``Component.specs`` JSON object.

``Component.specs`` is the canonical store for manufacturer and catalogue
specifications, including the free-form hardware attributes written by plugins
such as the Icecat importer. New values must be a bounded JSON object: string
keys, finite JSON values and at most two container levels (the root object plus
one level of nested objects or lists). The display layer still tolerates
unexpected historical shapes defensively.
"""

import math

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

MAX_COMPONENT_SPEC_KEYS = 200
MAX_COMPONENT_SPEC_KEY_LENGTH = 128
MAX_COMPONENT_SPEC_DEPTH = 2
MAX_COMPONENT_SPEC_LIST_ITEMS = 200
MAX_COMPONENT_SPEC_STRING_LENGTH = 4096

_TOO_DEEP = _("Specifications may be nested at most %(max)s levels deep.")
_FINITE = _("Specification values must be finite JSON values.")
_TOO_MANY_KEYS = _("Specifications may contain at most %(max)s keys.")
_TOO_MANY_LIST_ITEMS = _("Specification lists may contain at most %(max)s items.")
_STRING_TOO_LONG = _("Specification text values may be at most %(max)s characters long.")


def _validate_key(key: object) -> None:
    if not isinstance(key, str):
        raise ValidationError(_("Specification keys must be strings."))
    if not key.strip():
        raise ValidationError(_("Specification keys must not be empty."))
    if len(key) > MAX_COMPONENT_SPEC_KEY_LENGTH:
        raise ValidationError(
            _("Specification keys may be at most %(max)s characters long.") % {"max": MAX_COMPONENT_SPEC_KEY_LENGTH}
        )


def _validate_container_depth(depth: int) -> None:
    if depth > MAX_COMPONENT_SPEC_DEPTH:
        raise ValidationError(_TOO_DEEP % {"max": MAX_COMPONENT_SPEC_DEPTH})


def _validate_list(value: list, depth: int, budget: dict[str, int]) -> None:
    _validate_container_depth(depth)
    budget["list_items"] += len(value)
    if budget["list_items"] > MAX_COMPONENT_SPEC_LIST_ITEMS:
        raise ValidationError(_TOO_MANY_LIST_ITEMS % {"max": MAX_COMPONENT_SPEC_LIST_ITEMS})
    for item in value:
        _validate_value(item, depth + 1, budget)


def _validate_dict(value: dict, depth: int, budget: dict[str, int]) -> None:
    _validate_container_depth(depth)
    budget["keys"] += len(value)
    if budget["keys"] > MAX_COMPONENT_SPEC_KEYS:
        raise ValidationError(_TOO_MANY_KEYS % {"max": MAX_COMPONENT_SPEC_KEYS})
    for key, item in value.items():
        _validate_key(key)
        _validate_value(item, depth + 1, budget)


def _validate_value(value: object, depth: int, budget: dict[str, int]) -> None:
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, str):
        if len(value) > MAX_COMPONENT_SPEC_STRING_LENGTH:
            raise ValidationError(_STRING_TOO_LONG % {"max": MAX_COMPONENT_SPEC_STRING_LENGTH})
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(_FINITE)
        return
    if isinstance(value, list):
        _validate_list(value, depth, budget)
        return
    if isinstance(value, dict):
        _validate_dict(value, depth, budget)
        return
    raise ValidationError(_FINITE)


def validate_component_specs(value: object) -> dict:
    """Return ``value`` (``None`` normalizes to ``{}``) when it is a valid specs object."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(_("Specifications must be a JSON object."))
    budget = {"keys": len(value), "list_items": 0}
    if budget["keys"] > MAX_COMPONENT_SPEC_KEYS:
        raise ValidationError(_TOO_MANY_KEYS % {"max": MAX_COMPONENT_SPEC_KEYS})
    for key, item in value.items():
        _validate_key(key)
        _validate_value(item, MAX_COMPONENT_SPEC_DEPTH, budget)
    return value
