import logging

from itambox.logging_formatters import JsonLogFormatter
from itambox.middleware import get_current_request_id, get_current_tenant

__all__ = ["JsonLogFormatter", "RequestIDFilter"]


class RequestIDFilter(logging.Filter):
    """Inject the per-request id and active tenant id into every log record.

    ``get_current_request_id`` reads the ``_request_id`` contextvar that
    ``CurrentUserMiddleware`` sets at the start of each HTTP request (and that
    ``TaskContext`` sets for background work). Outside either context it returns
    ``None``, so we fall back to ``'-'`` to keep the formatter token populated.

    ``get_current_tenant`` reads the ``_current_tenant`` contextvar populated by
    ``TenantMiddleware`` or ``TaskContext``; the record carries the tenant's pk
    when one is bound and ``'-'`` otherwise.
    """

    def filter(self, record):
        record.request_id = str(get_current_request_id() or "-")
        tenant = get_current_tenant()
        tenant_id = getattr(tenant, "pk", None) if tenant is not None else None
        record.tenant_id = tenant_id if tenant_id is not None else "-"
        return True
