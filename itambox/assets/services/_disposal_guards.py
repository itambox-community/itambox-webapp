from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass


from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from ..models import Asset, AssetDisposal


def _active_disposal_error(asset: Asset) -> ValidationError | None:
    """The clean rejection for an asset that already owns an active disposal (#496)."""
    # unscoped: disposal and reservation evidence includes cancelled and soft-deleted rows; asset scope narrows
    # visibility
    if not AssetDisposal.all_objects.filter(asset=asset, cancelled_at__isnull=True).exists():
        return None
    return ValidationError(
        _("Asset '%(asset)s' already has an active disposal record. Cancel that disposal before recording a new one.")
        % {"asset": asset}
    )


def _assert_no_active_disposal(asset: Asset) -> None:
    """Reject an asset whose disposal lifecycle is owned by a record (#496).

    Kept as a helper so the checkout issuability check stays a single decision.
    """
    if _active_disposal_error(asset) is not None:
        raise ValidationError(_("Cannot check out an asset that has an active disposal record."))
