"""Asset services.

Implementation lives in the sibling modules; this package re-exports the
public service surface so ``assets.services.<name>`` keeps resolving to the
same objects.
"""

from ._disposal_guards import _active_disposal_error, _assert_no_active_disposal
from .assignments import (
    _run_scoped_custody_notification,
    active_assignment_of,
    checkin_asset,
    checkout_asset,
    logger,
    send_mail,
)
from .disposals import (
    DISPOSAL_METADATA_FIELDS,
    cancel_asset_disposal,
    disposal_service_payload,
    dispose_asset,
    update_asset_disposal,
)
from .kits import checkout_kit
from .repairs import (
    REPAIR_ACTION_CHOICES,
    REPAIR_ACTION_NONE,
    REPAIR_ACTION_REPLACE,
    REPAIR_ACTION_RETURN,
    active_repair_loan,
    complete_repair,
    issue_repair_loaner,
    repair_holder,
)

__all__ = [
    "DISPOSAL_METADATA_FIELDS",
    "REPAIR_ACTION_CHOICES",
    "REPAIR_ACTION_NONE",
    "REPAIR_ACTION_REPLACE",
    "REPAIR_ACTION_RETURN",
    "_active_disposal_error",
    "_assert_no_active_disposal",
    "_run_scoped_custody_notification",
    "active_assignment_of",
    "active_repair_loan",
    "cancel_asset_disposal",
    "checkin_asset",
    "checkout_asset",
    "checkout_kit",
    "complete_repair",
    "disposal_service_payload",
    "dispose_asset",
    "issue_repair_loaner",
    "logger",
    "repair_holder",
    "send_mail",
    "update_asset_disposal",
]
