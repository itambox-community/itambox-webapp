"""Shared constants for the compliance views package."""

import re
from datetime import timedelta

VIEW_CUSTODY_RECEIPT_PERMISSION = "compliance.view_custodyreceipt"
PREPARE_CUSTODY_RECEIPT_PERMISSION = "compliance.prepare_custodyreceipt"
EXPORT_CUSTODY_RECEIPT_PERMISSION = "compliance.export_custodyreceipt"
CUSTODY_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{64}")
CUSTODY_SIGNING_SESSION_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{64}")
CUSTODY_LINK_TTL = timedelta(days=7)
