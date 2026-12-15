"""Black-box tenant-isolation canary crawler across UI, REST, and GraphQL read surfaces (#1153).

Rather than maintaining a hand-written list of endpoints, this suite walks the
live URL resolver (UI ``ObjectListView`` / ``ObjectDetailView`` and DRF
``ViewSetMixin`` list/retrieve routes) and the live Strawberry GraphQL schema.

Two isolated tenants (A and B) are created. Every tenant-scoped model in
Tenant B is seeded with a unique canary marker. Authenticated as a non-superuser
member of Tenant A holding all ``view_*`` permissions:

1. Every registered UI list view, REST collection, and GraphQL list/connection
   field must never leak any Tenant-B canary string in its response body.
2. Every registered UI detail view and REST retrieve endpoint addressed with a
   Tenant-B primary key must return ``404`` (never ``200`` and never ``403``
   which would act as a cross-tenant existence oracle).
3. A fault-injection self-test verifies the crawler fails closed when a read
   path is temporarily left unscoped.
"""

from __future__ import annotations

import datetime
import json
import re
import socket
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import Client, TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone
from graphql.type import GraphQLEnumType, GraphQLList, GraphQLNonNull, GraphQLObjectType, GraphQLScalarType
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.viewsets import ViewSetMixin

from assets.filters import AssetReservationFilterSet
from assets.models import (
    Asset,
    AssetAssignment,
    AssetDisposal,
    AssetMaintenance,
    AssetRequest,
    AssetReservation,
    AssetRole,
    AssetTagSequence,
    AssetType,
    Category,
    Manufacturer,
    StatusLabel,
    Supplier,
    Warranty,
)
from assets.services import checkout_asset
from assets.views.asset_views import AssetListView
from compliance.models import AuditSession, CustodyTemplate, SignatureProviderConfig
from core.context import set_current_user
from core.filters import ObjectChangeFilterSet
from core.managers import (
    ExplicitScopeManager,
    ExplicitScopeSoftDeleteManager,
    set_current_all_accessible,
    set_current_tenant,
    set_current_tenant_group,
)
from core.models import ObjectChange
from core.schema import schema as graphql_schema
from core.tasks.context import TaskContext
from core.tests.mixins import TenantTestMixin, grant
from extras.models import (
    AlertLog,
    AlertRule,
    EventRule,
    JournalEntry,
    NotificationChannel,
    ReportTemplate,
    SavedFilter,
    WebhookEndpoint,
)
from inventory.models import (
    Accessory,
    AccessoryAssignment,
    AccessoryStock,
    Component,
    ComponentAllocation,
    ComponentStock,
    Consumable,
    ConsumableAssignment,
    ConsumableStock,
    Kit,
    KitItem,
)
from inventory.services import checkout_inventory_item, create_component_allocation
from itambox.views.generic import ObjectDetailView, ObjectListView
from licenses.models import License, LicenseSeatAssignment
from organization.models import (
    AssetHolder,
    Contact,
    CostCenter,
    Location,
    Role,
    Site,
    Tenant,
    TenantGroup,
    TenantResourceGrantExpiryRun,
)
from procurement.models import Contract, PurchaseOrder, PurchaseOrderLine
from software.models import InstalledSoftware, Software
from subscriptions.models import Subscription, SubscriptionAssignment
from users.filters import UserGroupFilterSet
from users.models import Token

User = get_user_model()

CANARY = "ITAMBOXCANARY9F3A7C"
CANARY_SLUG = "itamboxcanary9f3a7c"
CANARY_LOWER = CANARY.lower()

_PK_PARAM_RE = re.compile(r"<(?:int:)?pk>|\(\?P<pk>[^)]+\)")
_UNRESOLVED_PARAM_RE = re.compile(r"<[^>]+>|\(\?P<[^>]+>")


def _walk_url_patterns(patterns, prefix: str = ""):
    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _walk_url_patterns(entry.url_patterns, prefix + str(entry.pattern))
        elif isinstance(entry, URLPattern):
            yield prefix + str(entry.pattern), entry


def _clean_route(route: str) -> str:
    return "/" + route.replace("^", "").replace("$", "").lstrip("/")


def _is_explicit_scope_model(model) -> bool:
    if model is None:
        return False
    return isinstance(getattr(model, "objects", None), (ExplicitScopeManager, ExplicitScopeSoftDeleteManager))


def _view_model(view_cls):
    qs = getattr(view_cls, "queryset", None)
    if qs is not None:
        return qs.model
    return getattr(view_cls, "model", None)


def _discover_ui_surfaces():
    lists: list[tuple[str, type]] = []
    details: list[tuple[str, type, type | None]] = []
    seen_lists: set[str] = set()
    seen_details: set[str] = set()

    for raw_route, pattern in _walk_url_patterns(get_resolver().url_patterns):
        if raw_route.startswith("api/"):
            continue
        view_cls = getattr(pattern.callback, "view_class", None)
        if view_cls is None:
            continue
        cleaned = _clean_route(raw_route)
        if issubclass(view_cls, ObjectListView):
            if not _UNRESOLVED_PARAM_RE.search(cleaned) and cleaned not in seen_lists:
                seen_lists.add(cleaned)
                lists.append((cleaned, view_cls))
        elif issubclass(view_cls, ObjectDetailView):
            if _PK_PARAM_RE.search(cleaned) and cleaned not in seen_details:
                seen_details.add(cleaned)
                details.append((cleaned, view_cls, _view_model(view_cls)))

    return sorted(lists, key=lambda item: item[0]), sorted(details, key=lambda item: item[0])


def _discover_rest_surfaces():
    lists: list[tuple[str, type]] = []
    details: list[tuple[str, type, type | None]] = []
    seen_lists: set[str] = set()
    seen_details: set[str] = set()

    for raw_route, pattern in _walk_url_patterns(get_resolver().url_patterns):
        if not raw_route.startswith("api/") or r"\.(?P<format>" in raw_route:
            continue
        callback = pattern.callback
        view_cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
        if view_cls is None or not issubclass(view_cls, ViewSetMixin):
            continue
        actions = getattr(callback, "actions", {})
        cleaned = _clean_route(raw_route)
        if actions.get("get") == "list":
            if not _UNRESOLVED_PARAM_RE.search(cleaned) and cleaned not in seen_lists:
                seen_lists.add(cleaned)
                lists.append((cleaned, view_cls))
        elif actions.get("get") == "retrieve":
            if _PK_PARAM_RE.search(cleaned) and cleaned not in seen_details:
                seen_details.add(cleaned)
                details.append((cleaned, view_cls, _view_model(view_cls)))

    return sorted(lists, key=lambda item: item[0]), sorted(details, key=lambda item: item[0])


def _unwrap_non_null(gql_type):
    while isinstance(gql_type, GraphQLNonNull):
        gql_type = gql_type.of_type
    return gql_type


def _scalar_selection(obj_type: GraphQLObjectType) -> list[str]:
    selected = []
    for field_name, field in obj_type.fields.items():
        if field.args:
            continue
        inner = _unwrap_non_null(field.type)
        if isinstance(inner, (GraphQLScalarType, GraphQLEnumType)):
            selected.append(field_name)
    return selected[:12]


def _discover_graphql_list_queries() -> list[tuple[str, str]]:
    queries: list[tuple[str, str]] = []
    query_type = graphql_schema._schema.query_type
    for field_name, field in sorted(query_type.fields.items()):
        output_type = _unwrap_non_null(field.type)
        required_args = [name for name, arg in field.args.items() if isinstance(arg.type, GraphQLNonNull)]
        if isinstance(output_type, GraphQLList):
            if required_args:
                continue
            item_type = _unwrap_non_null(output_type.of_type)
            if isinstance(item_type, GraphQLObjectType):
                fields = _scalar_selection(item_type)
                if fields:
                    queries.append((field_name, f"query {{ {field_name} {{ {' '.join(fields)} }} }}"))
        elif isinstance(output_type, GraphQLObjectType) and "edges" in output_type.fields:
            if set(required_args) - {"first"}:
                continue
            edge_list = _unwrap_non_null(output_type.fields["edges"].type)
            edge_type = _unwrap_non_null(edge_list.of_type)
            node_type = _unwrap_non_null(edge_type.fields["node"].type)
            if isinstance(node_type, GraphQLObjectType):
                fields = _scalar_selection(node_type)
                if fields:
                    arg_clause = "(first: 50)" if "first" in field.args else ""
                    queries.append(
                        (
                            field_name,
                            f"query {{ {field_name}{arg_clause} {{ edges {{ node {{ {' '.join(fields)} }} }} }} }}",
                        )
                    )
    return queries


def _seed_tenant_b_canaries() -> tuple[Tenant, dict[type, object]]:
    """Seed one Tenant-B canary object per tenant-scoped domain model."""
    today = timezone.localdate()
    now = timezone.now()
    objs: dict[type, object] = {}

    group_b = TenantGroup.objects.create(name=f"{CANARY} Group", slug=f"{CANARY_SLUG}-group")
    objs[TenantGroup] = group_b

    tenant_b = Tenant.objects.create(name=f"{CANARY} Tenant", slug=f"{CANARY_SLUG}-tenant", group=group_b)
    objs[Tenant] = tenant_b

    user_b = User.objects.create_user(
        username=f"user_{CANARY_SLUG}",
        email=f"{CANARY_SLUG}@tenantb.test",
        password="password",
    )
    admin_b = User.objects.create_superuser(
        username=f"admin_{CANARY_SLUG}",
        email=f"admin_{CANARY_SLUG}@tenantb.test",
        password="password",
    )

    site_b = Site.objects.create(name=f"{CANARY} Site", slug=f"{CANARY_SLUG}-site", tenant=tenant_b)
    objs[Site] = site_b

    loc_b = Location.objects.create(name=f"{CANARY} Location", slug=f"{CANARY_SLUG}-loc", site=site_b, tenant=tenant_b)
    objs[Location] = loc_b

    cc_b = CostCenter.objects.create(
        name=f"{CANARY} CostCenter", slug=f"{CANARY_SLUG}-cc", code="CC-B9F3", tenant=tenant_b
    )
    objs[CostCenter] = cc_b

    holder_b = AssetHolder.objects.create(
        first_name=CANARY,
        last_name="Holder",
        upn=f"{CANARY_SLUG}@tenantb.test",
        email=f"{CANARY_SLUG}@tenantb.test",
        tenant=tenant_b,
    )
    objs[AssetHolder] = holder_b

    contact_b = Contact.objects.create(
        name=f"{CANARY} Contact",
        email=f"contact-{CANARY_SLUG}@tenantb.test",
        tenant=tenant_b,
    )
    objs[Contact] = contact_b

    role_b = Role.objects.create(name=f"{CANARY} Role", slug=f"{CANARY_SLUG}-role", tenant=tenant_b, permissions=[])
    objs[Role] = role_b
    grant(user_b, tenant_b, role_b)
    objs[User] = user_b

    objs[TenantResourceGrantExpiryRun] = TenantResourceGrantExpiryRun.objects.create(
        tenant=tenant_b,
        schedule_slot=now,
        cutoff=now,
    )

    # Shared catalog prerequisites (no canary strings).
    manufacturer = Manufacturer.objects.create(name="CanarySharedMfr", slug="canary-shared-mfr")
    category = Category.objects.create(
        name="CanarySharedCat",
        slug="canary-shared-cat",
        applies_to={"asset": True, "accessory": True, "component": True, "consumable": True},
    )
    asset_role = AssetRole.objects.create(name="CanarySharedRole", slug="canary-shared-role")
    status_avail = StatusLabel.objects.create(name="CanaryAvail", slug="canary-avail", type="deployable")
    status_deployed = StatusLabel.objects.create(name="CanaryDeployed", slug="canary-deployed", type="deployed")
    status_retired = StatusLabel.objects.create(name="CanaryRetired", slug="canary-retired", type="archived")
    asset_type = AssetType.objects.create(
        manufacturer=manufacturer,
        model="CanarySharedModel",
        slug="canary-shared-model",
        asset_role=asset_role,
        requestable=True,
    )

    supplier_b = Supplier.objects.create(name=f"{CANARY} Supplier", slug=f"{CANARY_SLUG}-sup", tenant=tenant_b)
    objs[Supplier] = supplier_b

    objs[AssetTagSequence] = AssetTagSequence.objects.create(prefix="CNRYB", tenant=tenant_b)

    asset_b = Asset.objects.create(
        name=f"{CANARY} Asset",
        asset_tag=f"{CANARY}-TAG1",
        serial_number=f"{CANARY}-SN1",
        asset_type=asset_type,
        status=status_avail,
        location=loc_b,
        tenant=tenant_b,
    )
    objs[Asset] = asset_b

    disposed_asset_b = Asset.objects.create(
        name=f"{CANARY} DisposedAsset",
        asset_tag=f"{CANARY}-TAG2",
        serial_number=f"{CANARY}-SN2",
        asset_type=asset_type,
        status=status_retired,
        location=loc_b,
        tenant=tenant_b,
    )

    with TaskContext(tenant_id=tenant_b.pk, user_id=admin_b.pk, operation="test.canary_crawler.seed"):
        checkout_asset(
            asset=asset_b,
            holder=holder_b,
            user=admin_b,
            notes=f"{CANARY} Assignment",
            status=status_deployed,
            _suppress_custody_receipt=True,
        )
    asset_b.refresh_from_db()
    objs[AssetAssignment] = AssetAssignment.objects.get(asset=asset_b, is_active=True)
    objs[AssetMaintenance] = AssetMaintenance.objects.create(
        asset=asset_b,
        start_date=today,
        description=f"{CANARY} Maintenance",
        notes=f"{CANARY} MaintNotes",
    )
    objs[AssetReservation] = AssetReservation.objects.create(
        asset=asset_b,
        reserved_for=holder_b,
        start_date=today + datetime.timedelta(days=10),
        end_date=today + datetime.timedelta(days=12),
        purpose=f"{CANARY} Reservation",
        notes=f"{CANARY} ResNotes",
    )
    objs[AssetDisposal] = AssetDisposal.objects.create(
        asset=disposed_asset_b,
        disposal_date=today,
        notes=f"{CANARY} Disposal",
    )
    objs[AssetRequest] = AssetRequest.objects.create(
        requester=user_b,
        asset_type=asset_type,
        qty=1,
        notes=f"{CANARY} Request",
        tenant=tenant_b,
    )
    objs[Warranty] = Warranty.objects.create(
        asset=asset_b,
        supplier=supplier_b,
        start_date=today,
        end_date=today + datetime.timedelta(days=365),
        reference=f"{CANARY}-WARR",
        notes=f"{CANARY} Warranty",
    )

    # Inventory (catalog + stocks + assignments via canonical services)
    acc_b = Accessory.objects.create(
        name=f"{CANARY} Accessory",
        slug=f"{CANARY_SLUG}-acc",
        manufacturer=manufacturer,
        category=category,
        tenant=tenant_b,
    )
    objs[Accessory] = acc_b
    objs[AccessoryStock] = AccessoryStock.objects.create(accessory=acc_b, location=loc_b, tenant=tenant_b, qty=5)

    comp_b = Component.objects.create(
        name=f"{CANARY} Component",
        slug=f"{CANARY_SLUG}-comp",
        manufacturer=manufacturer,
        category=category,
        tenant=tenant_b,
    )
    objs[Component] = comp_b
    objs[ComponentStock] = ComponentStock.objects.create(component=comp_b, location=loc_b, tenant=tenant_b, qty=5)

    cons_b = Consumable.objects.create(
        name=f"{CANARY} Consumable",
        slug=f"{CANARY_SLUG}-cons",
        manufacturer=manufacturer,
        category=category,
        tenant=tenant_b,
    )
    objs[Consumable] = cons_b
    objs[ConsumableStock] = ConsumableStock.objects.create(consumable=cons_b, location=loc_b, tenant=tenant_b, qty=5)

    with TaskContext(tenant_id=tenant_b.pk, user_id=admin_b.pk, operation="test.canary_crawler.seed"):
        objs[AccessoryAssignment] = checkout_inventory_item(
            item=acc_b,
            qty=1,
            holder=holder_b,
            user=admin_b,
            notes=f"{CANARY} AccAssign",
            source_location=loc_b,
        )
        objs[ComponentAllocation] = create_component_allocation(
            comp_b,
            1,
            holder=holder_b,
            user=admin_b,
            notes=f"{CANARY} CompAlloc",
        )
        objs[ConsumableAssignment] = checkout_inventory_item(
            item=cons_b,
            qty=1,
            holder=holder_b,
            user=admin_b,
            notes=f"{CANARY} ConsAssign",
            source_location=loc_b,
        )

    kit_b = Kit.objects.create(name=f"{CANARY} Kit", description=f"{CANARY} KitDesc", tenant=tenant_b)
    objs[Kit] = kit_b
    objs[KitItem] = KitItem.objects.create(kit=kit_b, accessory=acc_b, qty=1)

    # Software, licenses, subscriptions
    sw_b = Software.objects.create(
        name=f"{CANARY} Software",
        manufacturer=manufacturer,
        description=f"{CANARY} SwDesc",
        tenant=tenant_b,
    )
    objs[Software] = sw_b
    objs[InstalledSoftware] = InstalledSoftware.objects.create(asset=asset_b, software=sw_b)

    lic_b = License.objects.create(
        name=f"{CANARY} License",
        software=sw_b,
        seats=5,
        notes=f"{CANARY} LicNotes",
        tenant=tenant_b,
    )
    objs[License] = lic_b
    objs[LicenseSeatAssignment] = LicenseSeatAssignment.objects.create(
        license=lic_b,
        assigned_holder=holder_b,
        notes=f"{CANARY} SeatNotes",
    )

    asset_ct = ContentType.objects.get_for_model(Asset)
    sub_b = Subscription.objects.create(
        name=f"{CANARY} Subscription",
        slug=f"{CANARY_SLUG}-sub",
        supplier=supplier_b,
        description=f"{CANARY} SubDesc",
        tenant=tenant_b,
    )
    objs[Subscription] = sub_b
    objs[SubscriptionAssignment] = SubscriptionAssignment.objects.create(
        subscription=sub_b,
        content_type=asset_ct,
        object_id=asset_b.pk,
        notes=f"{CANARY} SubAssign",
    )

    # Procurement
    objs[Contract] = Contract.objects.create(
        name=f"{CANARY} Contract",
        contract_number=f"{CANARY}-CTR1",
        supplier=supplier_b,
        start_date=today,
        end_date=today + datetime.timedelta(days=365),
        notes=f"{CANARY} ContractNotes",
        tenant=tenant_b,
    )
    po_b = PurchaseOrder.objects.create(
        order_number=f"{CANARY}-PO1",
        supplier=supplier_b,
        destination_location=loc_b,
        notes=f"{CANARY} PONotes",
        tenant=tenant_b,
    )
    objs[PurchaseOrder] = po_b
    objs[PurchaseOrderLine] = PurchaseOrderLine.objects.create(
        purchase_order=po_b,
        asset_type=asset_type,
        qty_ordered=1,
        tenant=tenant_b,
    )

    # Compliance
    objs[AuditSession] = AuditSession.objects.create(
        name=f"{CANARY} AuditSession",
        location=loc_b,
        created_by=user_b,
        tenant=tenant_b,
    )
    objs[CustodyTemplate] = CustodyTemplate.objects.create(
        name=f"{CANARY} CustodyTemplate",
        eula_text=f"{CANARY} EULA text",
        tenant=tenant_b,
    )
    objs[SignatureProviderConfig] = SignatureProviderConfig.objects.create(
        name=f"{CANARY} SigProvider",
        provider="canary_provider",
        tenant=tenant_b,
    )

    # Core & Extras
    objs[ObjectChange] = ObjectChange.objects.create(
        tenant=tenant_b,
        user_name=f"{CANARY} User",
        request_id=uuid.uuid4(),
        action="update",
        changed_object_type=asset_ct,
        changed_object_id=asset_b.pk,
        object_repr=f"{CANARY} ObjectChange",
    )
    objs[JournalEntry] = JournalEntry.objects.create(
        content_object=asset_b,
        comment=f"{CANARY} Journal",
        tenant=tenant_b,
    )
    objs[NotificationChannel] = NotificationChannel.objects.create(
        name=f"{CANARY} Channel",
        channel_type="email",
        config={"recipients": f"{CANARY_SLUG}@tenantb.test"},
        tenant=tenant_b,
    )
    alert_rule_b = AlertRule.objects.create(
        name=f"{CANARY} AlertRule",
        description=f"{CANARY} AlertDesc",
        alert_type="low_stock",
        threshold_value=5,
        tenant=tenant_b,
    )
    objs[AlertRule] = alert_rule_b
    objs[AlertLog] = AlertLog.objects.create(
        rule=alert_rule_b,
        subject=f"{CANARY} AlertSubject",
        message=f"{CANARY} AlertMessage",
        content_type=asset_ct,
        object_id=asset_b.pk,
        tenant=tenant_b,
    )
    objs[EventRule] = EventRule.objects.create(
        name=f"{CANARY} EventRule",
        model=asset_ct,
        events=["create"],
        action_type="notification",
        tenant=tenant_b,
    )
    public_dns = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))]
    with mock.patch("core.validators.socket.getaddrinfo", return_value=public_dns):
        objs[WebhookEndpoint] = WebhookEndpoint.objects.create(
            name=f"{CANARY} Webhook",
            url=f"https://example.com/{CANARY_SLUG}",
            tenant=tenant_b,
        )
    objs[ReportTemplate] = ReportTemplate.objects.create(
        name=f"{CANARY} ReportTemplate",
        description=f"{CANARY} ReportDesc",
        report_type="asset_summary",
        tenant=tenant_b,
    )
    objs[SavedFilter] = SavedFilter.objects.create(
        name=f"{CANARY} SavedFilter",
        description=f"{CANARY} FilterDesc",
        content_type=asset_ct,
        parameters={},
        shared=True,
        created_by=user_b,
        tenant=tenant_b,
    )

    return tenant_b, objs


class TenantIsolationCanaryCrawlerTests(TenantTestMixin, TestCase):
    """Mechanically crawl UI, REST, and GraphQL read surfaces for Tenant-B canary leaks."""

    @classmethod
    def setUpTestData(cls):
        all_view_perms = sorted(
            f"{app_label}.{codename}"
            for app_label, codename in Permission.objects.filter(codename__startswith="view_").values_list(
                "content_type__app_label", "codename"
            )
        )
        cls.tenant_a = Tenant.objects.create(name="Canary Alpha", slug="canary-alpha")
        cls.user_a = User.objects.create_user(
            username="canary_alpha_reader",
            email="reader@alpha.test",
            password="password",
        )
        cls.role_a = Role.objects.create(
            tenant=cls.tenant_a,
            name="All Read Role",
            slug="canary-all-read",
            permissions=all_view_perms,
        )
        cls.grant(cls.user_a, cls.tenant_a, cls.role_a)
        cls.token_a = Token.objects.create(user=cls.user_a, tenant=cls.tenant_a, write_enabled=True)
        cls.tenant_b, cls.tenant_b_objects = _seed_tenant_b_canaries()

    def setUp(self):
        super().setUp()
        self.client_login_to_tenant(self.user_a, self.tenant_a)
        self.token_client = Client()
        self.token_headers = {"HTTP_AUTHORIZATION": f"Token {self.token_a.key}"}

    def _assert_no_canary(self, surface: str, response) -> None:
        self.assertNotEqual(response.status_code, 500, f"{surface} returned HTTP 500")
        body = response.content.decode("utf-8", errors="replace").lower()
        pos = body.find(CANARY_LOWER)
        if pos != -1:
            snippet = body[max(0, pos - 80) : pos + 120].replace("\n", " ")
            self.fail(f"Tenant-B canary leaked on {surface} (HTTP {response.status_code}): ...{snippet}...")

    def _crawl_ui_list(self, route: str) -> None:
        response = self.client.get(route)
        self._assert_no_canary(f"UI list {route}", response)

    def test_ui_list_views_never_leak_tenant_b_canaries(self):
        ui_lists, _ = _discover_ui_surfaces()
        self.assertGreaterEqual(len(ui_lists), 50, "Expected resolver discovery to enumerate UI ObjectListViews")

        for route, _view_cls in ui_lists:
            with self.subTest(route=route):
                self._crawl_ui_list(route)

    def test_ui_detail_views_return_404_for_tenant_b_pks(self):
        _, ui_details = _discover_ui_surfaces()
        checked = 0
        for route_template, _view_cls, model in ui_details:
            if not _is_explicit_scope_model(model) or model not in self.tenant_b_objects:
                continue
            target_pk = self.tenant_b_objects[model].pk
            url = _PK_PARAM_RE.sub(str(target_pk), route_template, count=1)
            if _UNRESOLVED_PARAM_RE.search(url):
                continue
            checked += 1
            with self.subTest(url=url, model=model._meta.label):
                response = self.client.get(url)
                self.assertEqual(
                    response.status_code,
                    404,
                    f"UI detail {url} ({model._meta.label}) returned HTTP {response.status_code}, expected 404",
                )
                self._assert_no_canary(f"UI detail {url}", response)

        self.assertGreaterEqual(checked, 25, "Expected resolver discovery to test >=25 scoped UI detail routes")

    def test_rest_collections_and_details_isolate_tenant_b(self):
        rest_lists, rest_details = _discover_rest_surfaces()
        self.assertGreaterEqual(len(rest_lists), 50, "Expected resolver discovery to enumerate REST collections")

        with (
            mock.patch.object(UserRateThrottle, "allow_request", return_value=True),
            mock.patch.object(AnonRateThrottle, "allow_request", return_value=True),
        ):
            for route, _view_cls in rest_lists:
                with self.subTest(collection=route):
                    response = self.token_client.get(route, **self.token_headers)
                    self._assert_no_canary(f"REST list {route}", response)

            checked_details = 0
            for route_template, _view_cls, model in rest_details:
                if not _is_explicit_scope_model(model) or model not in self.tenant_b_objects:
                    continue
                target_pk = self.tenant_b_objects[model].pk
                url = _PK_PARAM_RE.sub(str(target_pk), route_template, count=1)
                if _UNRESOLVED_PARAM_RE.search(url):
                    continue
                checked_details += 1
                with self.subTest(detail=url, model=model._meta.label):
                    response = self.token_client.get(url, **self.token_headers)
                    self.assertEqual(
                        response.status_code,
                        404,
                        f"REST detail {url} ({model._meta.label}) returned HTTP {response.status_code}, expected 404",
                    )
                    self._assert_no_canary(f"REST detail {url}", response)

        self.assertGreaterEqual(
            checked_details, 35, "Expected resolver discovery to test >=35 scoped REST detail routes"
        )

    def test_graphql_list_fields_never_leak_tenant_b_canaries(self):
        queries = _discover_graphql_list_queries()
        self.assertGreaterEqual(len(queries), 10, "Expected schema discovery to enumerate GraphQL list fields")

        with (
            mock.patch.object(UserRateThrottle, "allow_request", return_value=True),
            mock.patch.object(AnonRateThrottle, "allow_request", return_value=True),
        ):
            for field_name, query_doc in queries:
                with self.subTest(field=field_name):
                    response = self.token_client.post(
                        "/graphql/",
                        data=json.dumps({"query": query_doc}),
                        content_type="application/json",
                        **self.token_headers,
                    )
                    self.assertEqual(response.status_code, 200, f"GraphQL {field_name} returned {response.status_code}")
                    payload = response.json()
                    self.assertFalse(payload.get("errors"), f"GraphQL {field_name} errors: {payload.get('errors')}")
                    self._assert_no_canary(f"GraphQL {field_name}", response)

    def test_crawler_fails_closed_when_a_read_path_is_unscoped(self):
        """Fault-injection proof: a deliberately unscoped queryset makes the crawler fail."""
        with mock.patch.object(AssetListView, "get_queryset", lambda _self: Asset.objects.all()):
            with self.assertRaisesRegex(AssertionError, "Tenant-B canary leaked"):
                self._crawl_ui_list("/assets/assets/")

        # Removing the unscoped override restores a clean pass.
        self._crawl_ui_list("/assets/assets/")

    def test_user_choice_filters_isolate_tenant_b_across_scopes(self):
        """User dropdown filters scope to visible tenant members across all non-system scopes."""
        user_b = self.tenant_b_objects[User]
        group_a = TenantGroup.objects.create(name="Canary Alpha Group", slug="canary-alpha-group")
        self.tenant_a.group = group_a
        self.tenant_a.save(update_fields=["group"])

        # Single-tenant, group, and all-accessible scopes all see user_a and hide user_b.
        for scope_mode in ("tenant", "group", "all_accessible"):
            with self.subTest(scope_mode=scope_mode):
                set_current_user(self.user_a)
                set_current_tenant(self.tenant_a if scope_mode == "tenant" else None)
                set_current_tenant_group(group_a if scope_mode == "group" else None)
                set_current_all_accessible(scope_mode == "all_accessible")
                for filter_cls, field_name in (
                    (AssetReservationFilterSet, "created_by"),
                    (ObjectChangeFilterSet, "user"),
                    (UserGroupFilterSet, "members"),
                ):
                    pks = set(filter_cls().form.fields[field_name].queryset.values_list("pk", flat=True))
                    self.assertIn(self.user_a.pk, pks)
                    self.assertNotIn(user_b.pk, pks)

        # Scope.SYSTEM (superuser without tenant filter) keeps full user visibility.
        superuser = User.objects.create_superuser(
            username="canary_global_admin", email="global@alpha.test", password="password"
        )
        set_current_user(superuser)
        set_current_tenant(None)
        set_current_tenant_group(None)
        set_current_all_accessible(False)
        system_pks = set(AssetReservationFilterSet().form.fields["created_by"].queryset.values_list("pk", flat=True))
        self.assertIn(self.user_a.pk, system_pks)
        self.assertIn(user_b.pk, system_pks)
