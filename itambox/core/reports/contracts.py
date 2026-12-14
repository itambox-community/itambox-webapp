"""Contracts shared by the report orchestration and the domain providers."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, Self, cast

from django.db.models import Q

from .rows import group_key_for, report_row, sample_group_key_for, sample_report_row


class _ReportTemplate(Protocol):
    included_columns: Sequence[str] | None
    group_by_field: str


class _ReportQueryset(Protocol):
    def count(self) -> int:
        raise NotImplementedError

    def filter(self, *args: object, **kwargs: object) -> Self:
        raise NotImplementedError

    def __getitem__(self, key: slice) -> Iterable[object]:
        raise NotImplementedError


PUBLIC_REPORT_TYPES = (
    "asset_summary",
    "license_utilization",
    "subscription_renewals",
    "asset_maintenance",
    "asset_depreciation",
    "software_inventory",
    "contract_renewals",
    "warranty_expiration",
    "asset_disposal_eol",
    "hardware_inventory",
    "custody_compliance",
)

#: Upper bound on the rows any one report renders.
ROW_LIMIT = 500


def record_window_state(queryset: object, records: Sequence[object], row_limit: int) -> tuple[bool, int | None]:
    """``(truncated, total_rows)`` for a materialized record window.

    A window shorter than the limit is never truncated and needs no count; a
    full window gets one determinate count so the output surfaces can state
    both numbers. The extra query runs only when the window is full.
    """
    if len(records) < row_limit:
        return False, None
    total_rows = cast(_ReportQueryset, queryset).count()
    return total_rows > row_limit, total_rows


@dataclass(frozen=True)
class ReportRequest:
    """Immutable inputs for one report compilation.

    Providers must use these explicit values rather than ambient tenant or
    clock context.  ``filter_tenants`` and ``columns`` are tuples so a provider
    cannot accidentally mutate the scope used by another stage.
    """

    template: object
    active_tenant: object | None
    filter_tenants: tuple[object, ...]
    columns: tuple[str, ...]
    user: object | None
    as_of: datetime
    # Specification consumers are domain-owned.  The shared report contract
    # carries opaque DTOs so core never imports the assets application.
    specification_filters: tuple[object, ...] = ()
    specification_definitions: Mapping[object, object] = field(default_factory=dict)
    specification_export_references: tuple[object, ...] = ()


ReportRow = Mapping[str, object]
ReportSummary = Mapping[str, object]
ReportCellRenderer = Callable[..., object]
ReportGroupResolver = Callable[..., str]


@dataclass
class ReportResult:
    """Materialized domain output consumed by common grouping and rendering."""

    rows: list[ReportRow] = field(default_factory=list)
    summary_cards: list[ReportSummary] = field(default_factory=list)
    chart_svg: str = ""
    #: True when the scope held no data and the report shows its sample instead.
    is_sample: bool = False
    #: True when the compiled window stopped at the provider's row limit.
    truncated: bool = False
    #: Determinate total matching rows when the compiled window was full
    #: (``None`` when the scope fit entirely into the window).
    total_rows: int | None = None
    #: Optional domain-owned machine export built from the authorized record set.
    specification_export: object | None = None

    def __post_init__(self) -> None:
        self.rows = list(self.rows)
        self.summary_cards = list(self.summary_cards)


class ReportPermissionDenied(PermissionError):
    """Central report authorization denied a provider permission.

    Raised when the acting principal does not hold the provider's declared
    permission(s) on every tenant in the effective compile scope. It remains a
    ``PermissionError`` so interactive surfaces keep their existing 403
    mapping; scheduled runs record the distinct ``report.permission_denied``
    outcome.
    """


class ReportDefinition:
    """Base contract implemented by a domain report provider.

    A provider owns one report identifier end to end: which records it reads,
    how a row and a summary card render, and what the report shows while its
    scope is still empty. ``build_report_context`` centrally enforces every
    declared permission on every tenant in the effective compile scope; all
    declarations are required. An empty declaration or any unresolved or
    missing authorization fails closed. Active superusers pass. An actorless
    single-tenant scheduled compile must carry explicit system authorizations.
    ``tenant_field`` and
    ``allow_global_tenant`` are the tenant policy :meth:`scope_to_tenants`
    applies, and ``cells`` is both a row's content and its column order.

    Providers are registered once and shared across threads, so they must stay
    stateless: everything one compilation needs travels in its
    :class:`ReportRequest`.
    """

    #: Stable identifier persisted on ``ReportTemplate.report_type``.
    report_type: str

    #: The model permission(s) this report's data belongs to,
    #: ``app_label.codename``. Every declaration is required (all-or-deny)
    #: for every tenant of the effective scope by ``build_report_context``.
    #: A multi-model provider may require more than one.
    permission: str | tuple[str, ...]

    #: Queryset path from the reported model to its owning tenant.
    tenant_field: str = "tenant"

    #: True for a shared-catalogue model whose null-tenant rows belong in every
    #: tenant's report; False keeps a null-tenant row out as a system artifact.
    allow_global_tenant: bool = False

    #: Columns used when the template selects none.
    default_columns: tuple[str, ...] = ()

    #: Upper bound on the rows this report renders.
    row_limit: int = ROW_LIMIT

    #: Sentence template for a capped window. The default describes a single
    #: first-N slice; providers whose window is not one slice (hardware
    #: inventory caps per catalogue) override it so the disclosed numbers stay
    #: true.
    truncated_disclosure = "Showing the first %(limit)s of %(total)s matching rows."

    #: Column key -> ``renderer(record, request)``, in row order.
    cells: Mapping[str, ReportCellRenderer] = {}

    #: Column key -> the value the sample row shows for it.
    sample_cells: Mapping[str, str] = {}

    #: ``group_by_field`` -> ``resolver(record, request)`` for a row's group key.
    group_resolvers: Mapping[str, ReportGroupResolver] = {}

    #: ``group_by_field`` -> the grouping key the sample row carries.
    sample_group_keys: Mapping[str, str] = {}

    # -- metadata-driven helpers ------------------------------------------

    def build_columns(self, template: object) -> tuple[str, ...]:
        return tuple(cast(_ReportTemplate, template).included_columns or self.default_columns)

    def required_permissions(self) -> tuple[str, ...]:
        """Return the permissions declared by this provider's metadata."""
        if isinstance(self.permission, str):
            return (self.permission,)
        return tuple(self.permission)

    def scope_to_tenants(
        self,
        queryset: object,
        request: ReportRequest,
        tenant_field: str | None = None,
    ) -> object:
        """Restrict a queryset to the report's tenant scope.

        ``filter_tenants`` wins when the template pins a constellation,
        otherwise the active tenant does.  With neither, the caller has passed
        the cross-tenant gate and the central provider-domain permission check,
        so the queryset stays global.
        """
        field_path = tenant_field or self.tenant_field
        if request.filter_tenants:
            criteria = Q(**{f"{field_path}__in": request.filter_tenants})
        elif request.active_tenant:
            criteria = Q(**{field_path: request.active_tenant})
        else:
            return queryset
        if self.allow_global_tenant:
            criteria |= Q(**{f"{field_path}__isnull": True})
        return cast(_ReportQueryset, queryset).filter(criteria)

    def row_for(
        self,
        record: object,
        request: ReportRequest,
        cells: Mapping[str, ReportCellRenderer] | None = None,
    ) -> ReportRow:
        """One rendered row, keyed by header label and grouped by this provider."""
        return report_row(
            self.cells if cells is None else cells,
            request.columns,
            record,
            request,
            self.group_key(record, request),
        )

    def group_key(self, record: object, request: ReportRequest) -> str:
        return group_key_for(
            cast(_ReportTemplate, request.template).group_by_field,
            self.group_resolvers,
            record,
            request,
        )

    def sample_row(self, request: ReportRequest) -> ReportRow:
        return sample_report_row(
            self.sample_cells,
            request.columns,
            sample_group_key_for(cast(_ReportTemplate, request.template).group_by_field, self.sample_group_keys),
        )

    # -- domain hooks ------------------------------------------------------

    def get_queryset(self, request: ReportRequest) -> object:
        """The tenant-scoped records this report reads."""
        raise NotImplementedError

    def build_rows(self, records: Sequence[object], request: ReportRequest) -> Sequence[ReportRow]:
        """Render the capped record window into report rows."""
        raise NotImplementedError

    def build_summary(self, queryset: object, request: ReportRequest) -> Sequence[ReportSummary]:
        """Summary cards for the whole scope, not just the rendered window."""
        raise NotImplementedError

    def build_chart(self, queryset: object, records: Sequence[object], request: ReportRequest) -> str:
        """The distribution chart, from the whole scope or the rendered window."""
        return ""

    def build_sample_summary(self, request: ReportRequest) -> Sequence[ReportSummary]:
        return []

    def build_sample_chart(self, request: ReportRequest) -> str:
        return ""

    def build_specification_export(
        self,
        records: Sequence[object],
        references: Sequence[object],
        *,
        definitions: Mapping[object, object] | None = None,
    ) -> object | None:
        """Build an optional domain-owned export from authorized records.

        Providers that support specifications may override this hook.  The
        shared shell deliberately treats the result as opaque and never
        imports a domain exporter.
        """
        return None

    # -- orchestration -----------------------------------------------------

    def build(self, request: ReportRequest) -> ReportResult:
        """Compile the report, falling back to its sample when the scope is empty.

        Override only when one report spans several querysets; a provider that
        reads a single model never needs to.
        """
        queryset = self.get_queryset(request)
        records = list(cast(_ReportQueryset, queryset)[: self.row_limit])
        rows = list(self.build_rows(records, request))
        truncated, total_rows = record_window_state(queryset, records, self.row_limit)
        specification_export = None
        if request.specification_export_references:
            specification_export = self.build_specification_export(
                records,
                request.specification_export_references,
                definitions=request.specification_definitions,
            )
        if not rows:
            result = self.build_sample(request)
            result.specification_export = specification_export
            return result
        return ReportResult(
            rows=rows,
            summary_cards=list(self.build_summary(queryset, request)),
            chart_svg=self.build_chart(queryset, records, request),
            truncated=truncated,
            total_rows=total_rows,
            specification_export=specification_export,
        )

    def build_sample(self, request: ReportRequest) -> ReportResult:
        """The illustrative result the designer previews against empty data."""
        return ReportResult(
            rows=[self.sample_row(request)],
            summary_cards=list(self.build_sample_summary(request)),
            chart_svg=self.build_sample_chart(request),
            is_sample=True,
        )
