import json
import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from model_bakery import baker

from assets.models import Asset, AssetRole, AssetType, Category, Depreciation, Manufacturer, StatusLabel, Supplier
from core.auth.ldap import _LDAPContextSnapshot
from core.authorization_cache import (
    _request_invalidation_state,
    begin_authorization_request,
    end_authorization_request,
    invalidate_authorization_topology,
    invalidate_user_authorization_cache,
)
from core.context import (
    _current_tenant,
    _descendant_group_ids_cache,
    get_current_all_accessible,
    get_current_membership,
    get_current_request_id,
    get_current_tenant,
    get_current_tenant_group,
    get_current_user,
    push_context,
    restore_context,
    scoped_context,
    set_current_all_accessible,
    set_current_tenant,
    set_current_tenant_group,
    snapshot_scope,
)
from core.managers import Scope
from core.tasks.context import TaskContext, task_failure_audit_context
from core.tenant_scope import get_ancestor_tenant_group_ids, get_descendant_tenant_group_ids
from core.tests.mixins import grant
from itambox.middleware import TenantMiddleware
from licenses.models import License
from organization.models import Location, Role, Site, Tenant, TenantGroup
from software.models import Software
from users.models import Token

User = get_user_model()


class MitigationsPhase3Tests(TestCase):
    def setUp(self):
        # Setup users, tenants, and membership
        self.staff = User.objects.create_user(username="staff_user", email="staff@example.com", password="password123")
        self.tenant_group = TenantGroup.objects.create(name="HQ Group", slug="hq-group")
        self.tenant = Tenant.objects.create(name="Tenant", slug="tenant", group=self.tenant_group)
        self.site = Site.objects.create(name="Site", slug="site")

        self.role = Role.objects.create(
            tenant=self.tenant,
            name="Staff Role",
            permissions=[
                "assets.view_asset",
                "software.view_software",
                "licenses.view_license",
            ],
        )
        self.membership = grant(self.staff, self.tenant, self.role).membership
        self.token = Token.objects.create(user=self.staff, tenant=self.tenant)

        # Setup related objects to query in select_related
        self.manufacturer = Manufacturer.objects.create(name="Dell", slug="dell")
        self.asset_role = AssetRole.objects.create(name="Laptop", slug="laptop")
        self.status = StatusLabel.objects.create(name="Ready", slug="ready", type=StatusLabel.TYPE_DEPLOYABLE)
        self.depreciation = Depreciation.objects.create(name="Standard", months=36)

        self.category = Category.objects.create(
            name="Laptop Cat",
            slug="laptop-cat",
            applies_to={"asset": True, "accessory": True, "component": True, "consumable": True},
        )
        self.asset_type = AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="Latitude 5540",
            slug="latitude-5540",
            category=self.category,
            asset_role=self.asset_role,
            depreciation=self.depreciation,
        )
        self.location = Location.objects.create(name="Office", slug="office", tenant=self.tenant, site=self.site)
        self.supplier = Supplier.objects.create(name="Dell Supplier", slug="dell-supplier")

        # Create Assets
        self.asset = Asset.objects.create(
            name="Laptop",
            asset_tag="TAG-1",
            asset_type=self.asset_type,
            status=self.status,
            tenant=self.tenant,
            location=self.location,
            supplier=self.supplier,
        )

        # Create Software & License
        self.software = Software.objects.create(name="Slack", manufacturer=self.manufacturer)
        self.license = License.objects.create(
            name="Slack License", software=self.software, tenant=self.tenant, seats=5, supplier=self.supplier
        )

        self.graphql_url = reverse("graphql")

    def tearDown(self):
        from core.managers import set_current_membership, set_current_tenant, set_current_tenant_group

        set_current_tenant(None)
        set_current_tenant_group(None)
        set_current_membership(None)

    def test_tenant_group_descendants_caching(self):
        root_group = baker.make(TenantGroup)
        child_group = baker.make(TenantGroup, parent=root_group)
        grandchild_group = baker.make(TenantGroup, parent=child_group)

        # Clear/initialize active group
        set_current_tenant_group(root_group)

        # Cache should be None initially
        self.assertIsNone(_descendant_group_ids_cache.get())

        # Trigger filter execution (runs DB query once for descendant list)
        list(Asset.objects.for_scope(Scope.current()))

        # Cache must contain group details now under the unified tree-cache key
        cache = _descendant_group_ids_cache.get()
        self.assertIsNotNone(cache)
        descendants_key = ("descendants", root_group.pk, True)
        self.assertIn(descendants_key, cache)
        self.assertEqual(set(cache[descendants_key]), {root_group.pk, child_group.pk, grandchild_group.pk})

        # Subsequent evaluations should execute 0 tenantgroup queries
        with self.assertNumQueries(2):  # exactly 2 queries: 1 to assets, 1 to assets (again)
            list(Asset.objects.for_scope(Scope.current()))
            list(Asset.objects.for_scope(Scope.current()))

    def test_graphql_assets_select_related(self):
        # Request all relation fields: asset_type, asset_role, status, location, tenant, supplier
        query = """
        {
          assets(requestedScope: SCOPE_PLACEHOLDER) {
            name
            assetType {
              model
              manufacturer {
                name
              }
              category {
                name
              }
            }
            assetRole {
              name
            }
            status {
              name
            }
            location {
              name
            }
            tenant {
              name
            }
            supplier {
              name
            }
          }
        }
        """.replace("SCOPE_PLACEHOLDER", f"{{ mode: TENANT, tenantId: {json.dumps(str(self.tenant.pk))} }}")

        def run_graphql_query():
            with CaptureQueriesContext(connection) as captured:
                response = self.client.post(
                    self.graphql_url,
                    data=json.dumps({"query": query}),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Token {self.token.key}",
                )
            return response, tuple(entry["sql"] for entry in captured.captured_queries)

        # First establish the fixed authentication/scope/loader cost with one asset.
        first_response, first_queries = run_graphql_query()
        self.assertEqual(first_response.status_code, 200)
        first_data = first_response.json()
        self.assertNotIn("errors", first_data)
        self.assertEqual(len(first_data["data"]["assets"]), 1)

        # Expand only the asset fixture. A joined/prefetched read must not add one
        # query per returned row, while authorization remains a fixed request cost.
        Asset.objects.create(
            name="Laptop 2",
            asset_tag="TAG-2",
            asset_type=self.asset_type,
            status=self.status,
            tenant=self.tenant,
            location=self.location,
            supplier=self.supplier,
        )
        second_response, second_queries = run_graphql_query()
        self.assertEqual(second_response.status_code, 200)
        second_data = second_response.json()
        self.assertNotIn("errors", second_data)
        self.assertEqual(len(second_data["data"]["assets"]), 2)

        def asset_read_queries(queries):
            return [sql for sql in queries if 'from "assets_asset"' in sql.lower()]

        first_asset_queries = asset_read_queries(first_queries)
        second_asset_queries = asset_read_queries(second_queries)
        self.assertEqual(len(first_asset_queries), 1)
        self.assertEqual(len(second_asset_queries), 1)
        self.assertIn('left outer join "assets_assettype"', second_asset_queries[0].lower())

        # Relation reads are constant as well: the expanded fixture must not cause
        # repeated prefetches, and total work may only grow by a bounded setup read.
        first_prefetch_queries = [sql for sql in first_queries if "assets_assettypefieldset" in sql.lower()]
        second_prefetch_queries = [sql for sql in second_queries if "assets_assettypefieldset" in sql.lower()]
        self.assertEqual(len(first_prefetch_queries), 1)
        self.assertEqual(len(second_prefetch_queries), 1)
        self.assertLessEqual(
            len(second_queries),
            len(first_queries) + 1,
            "GraphQL authorization/read query cost grew with fixture cardinality",
        )


class ContextLifecycleHelperTests(SimpleTestCase):
    def test_push_context_rejects_unknown_field(self):
        with self.assertRaises(TypeError):
            push_context(not_a_field=123)

    def test_scoped_context_restores_outer_state_and_tree_cache_on_exception(self):
        outer_tenant = object()
        inner_tenant = object()
        outer_user = object()
        inner_user = object()
        outer_tokens = push_context(tenant=outer_tenant, user=outer_user)
        try:
            _descendant_group_ids_cache.set({("sentinel", True): frozenset({1})})
            with self.assertRaises(RuntimeError):
                with scoped_context(tenant=inner_tenant, user=inner_user):
                    self.assertIs(get_current_tenant(), inner_tenant)
                    self.assertIs(get_current_user(), inner_user)
                    self.assertIsNone(_descendant_group_ids_cache.get())
                    _descendant_group_ids_cache.set({("inner", True): frozenset({2})})
                    raise RuntimeError("boom")
            self.assertIs(get_current_tenant(), outer_tenant)
            self.assertIs(get_current_user(), outer_user)
            self.assertEqual(_descendant_group_ids_cache.get(), {("sentinel", True): frozenset({1})})
        finally:
            restore_context(outer_tokens)

    def test_restore_context_resets_remaining_tokens_after_failure(self):
        outer_tenant = object()
        outer_user = object()
        outer = push_context(tenant=outer_tenant, user=outer_user)
        try:
            inner = push_context(tenant=object(), user=object())
            # Force the last token (reset first) to raise RuntimeError by resetting it ahead of time.
            bad_var, bad_token = inner[-1]
            bad_var.reset(bad_token)
            with self.assertRaises(RuntimeError):
                restore_context(inner)
            # Every other token in the batch still ran and restored the outer state.
            self.assertIs(get_current_tenant(), outer_tenant)
            self.assertIs(get_current_user(), outer_user)
        finally:
            restore_context(outer)

    def test_ldap_context_snapshot_uses_token_restore(self):
        outer_tenant = object()
        outer_group = object()
        outer = push_context(tenant=outer_tenant, tenant_group=outer_group, all_accessible=True)
        try:
            snap = _LDAPContextSnapshot.capture()
            set_current_tenant(object())
            set_current_tenant_group(None)
            set_current_all_accessible(False)
            snap.restore()
            self.assertIs(get_current_tenant(), outer_tenant)
            self.assertIs(get_current_tenant_group(), outer_group)
            self.assertTrue(get_current_all_accessible())
        finally:
            restore_context(outer)

    def test_tenant_middleware_restores_outer_scope_via_tokens(self):
        outer_tenant = object()
        outer = push_context(tenant=outer_tenant, all_accessible=False)
        try:
            mw = TenantMiddleware(get_response=lambda r: None)
            request = RequestFactory().get("/")
            prev = mw.process_request(request)
            self.assertIsNone(get_current_tenant())
            mw.process_response(request, None, prev)
            self.assertIs(get_current_tenant(), outer_tenant)

            # Calling process_response(prev=None) clears scope cleanly.
            mw.process_response(request, None, None)
            self.assertIsNone(get_current_tenant())
            self.assertIsNone(get_current_tenant_group())
            self.assertIsNone(get_current_membership())
            self.assertFalse(get_current_all_accessible())
        finally:
            restore_context(outer)

    def test_task_failure_audit_context_isolates_and_restores_exact_outer_state(self):
        outer_tenant = object()
        outer_user = object()
        outer_req_id = "outer-req-id"
        outer = push_context(request_id=outer_req_id, tenant=outer_tenant, user=outer_user)
        try:
            with task_failure_audit_context():
                self.assertNotEqual(get_current_request_id(), outer_req_id)
                self.assertIsNone(get_current_tenant())
                self.assertIsNone(get_current_user())
            self.assertEqual(get_current_request_id(), outer_req_id)
            self.assertIs(get_current_tenant(), outer_tenant)
            self.assertIs(get_current_user(), outer_user)
        finally:
            restore_context(outer)

    def test_snapshot_scope_restores_nested_mutation(self):
        outer_tenant = object()
        base = push_context(tenant=outer_tenant)
        try:
            snap = snapshot_scope()
            _current_tenant.set(object())
            restore_context(snap)
            self.assertIs(get_current_tenant(), outer_tenant)
        finally:
            restore_context(base)


class TaskContextInvalidationIsolationTests(TestCase):
    def test_inline_task_context_isolates_request_invalidation_state(self):
        user = User.objects.create_user(username="inline_task_user", password="pw")
        tenant = Tenant.objects.create(name="Inline Task Tenant", slug="inline-task-tenant")
        role = Role.objects.create(tenant=tenant, name="Viewer", permissions=["assets.view_asset"])
        grant(user, tenant, role)

        req_token = begin_authorization_request("outer-http-request")
        try:
            before_state = _request_invalidation_state.get()
            self.assertEqual(before_state[0], "outer-http-request")
            self.assertEqual(before_state[2], 0)

            with TaskContext(tenant_id=tenant.pk, user_id=user.pk):
                # Inside the inline task, the outer request's invalidation state is hidden;
                # TaskContext.__enter__ may lazily create a fresh state keyed by its own request_id.
                inner_state = _request_invalidation_state.get()
                self.assertIsNot(inner_state, before_state)
                if inner_state is not None:
                    self.assertNotEqual(inner_state[0], "outer-http-request")
                invalidate_user_authorization_cache(user)
                invalidate_authorization_topology()

            # After TaskContext exits, the enclosing request's exact state is restored.
            after_state = _request_invalidation_state.get()
            self.assertIs(after_state, before_state)
            self.assertEqual(after_state[0], "outer-http-request")
            self.assertEqual(after_state[1], {})
            self.assertEqual(after_state[2], 0)
        finally:
            end_authorization_request(req_token)


class TenantGroupTreeQueryEfficiencyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tree_user", password="pw")
        self.root = TenantGroup.objects.create(name="Root", slug="tree-root")

    def _add_group_and_tenant(self, index: int, *, parent=None, grant_access: bool = True):
        group = TenantGroup.objects.create(name=f"G{index}", slug=f"tree-g-{index}", parent=parent)
        tenant = Tenant.objects.create(name=f"T{index}", slug=f"tree-t-{index}", group=group)
        if grant_access:
            role = Role.objects.create(tenant=tenant, name=f"R{index}", permissions=["assets.view_supplier"])
            grant(self.user, tenant, role)
        Supplier.objects.create(name=f"Sup-{index}", tenant_group=group)
        return group, tenant

    def test_all_accessible_and_fully_authorized_group_queries_are_constant_in_group_count(self):
        self._add_group_and_tenant(1, parent=self.root)
        self._add_group_and_tenant(2, parent=self.root)
        # Warm user RBAC cache once per phase after topology changes so we measure
        # the TenantGroup tree + group-field scoping query count directly.

        def measure_scoping_queries(group_scope: str) -> tuple[int, list[int]]:
            invalidate_authorization_topology()
            # Pre-resolve accessible tenants so the measurement isolates tree/group scoping.
            from organization.access import accessible_tenant_ids

            accessible_tenant_ids(self.user)
            scope = Scope(Scope.ALL_ACCESSIBLE, user=self.user)
            with CaptureQueriesContext(connection) as ctx:
                pks = list(Supplier.objects.for_scope(scope, group_scope=group_scope).values_list("pk", flat=True))
            return len(ctx.captured_queries), pks

        small_visible_queries, small_visible_pks = measure_scoping_queries("visible")
        small_all_queries, small_all_pks = measure_scoping_queries("all")
        self.assertEqual(len(small_visible_pks), 2)
        self.assertEqual(len(small_all_pks), 2)

        for i in range(3, 11):
            self._add_group_and_tenant(i, parent=self.root)

        large_visible_queries, large_visible_pks = measure_scoping_queries("visible")
        large_all_queries, large_all_pks = measure_scoping_queries("all")
        self.assertEqual(len(large_visible_pks), 10)
        self.assertEqual(len(large_all_pks), 10)
        self.assertEqual(
            large_visible_queries,
            small_visible_queries,
            "ALL_ACCESSIBLE visible group scoping queries scaled with TenantGroup count",
        )
        self.assertEqual(
            large_all_queries,
            small_all_queries,
            "_fully_authorized_group_ids queries scaled with TenantGroup count",
        )

    def test_fully_authorized_group_ids_excludes_partially_authorized_parent(self):
        g_auth, _t_auth = self._add_group_and_tenant(101, parent=self.root, grant_access=True)
        _g_unauth, _t_unauth = self._add_group_and_tenant(102, parent=self.root, grant_access=False)
        root_sup = Supplier.objects.create(name="Root-Sup", tenant_group=self.root)
        auth_sup = Supplier.objects.create(name="Auth-Sup", tenant_group=g_auth)

        invalidate_authorization_topology()
        scope = Scope(Scope.ALL_ACCESSIBLE, user=self.user)
        visible_pks = set(Supplier.objects.for_scope(scope, group_scope="visible").values_list("pk", flat=True))
        writable_pks = set(Supplier.objects.for_scope(scope, group_scope="all").values_list("pk", flat=True))

        self.assertIn(root_sup.pk, visible_pks)
        self.assertIn(auth_sup.pk, visible_pks)
        self.assertNotIn(root_sup.pk, writable_pks)
        self.assertIn(auth_sup.pk, writable_pks)

    def test_topology_invalidation_clears_cached_tenant_group_tree(self):
        child = TenantGroup.objects.create(name="Child", slug="tree-child", parent=self.root)
        self.assertEqual(get_descendant_tenant_group_ids(self.root.pk, live_only=True), {self.root.pk, child.pk})
        self.assertEqual(get_ancestor_tenant_group_ids(child.pk, live_only=True), {self.root.pk, child.pk})

        # Creating a grandchild triggers topology invalidation (via signal / explicit call),
        # so the cached tree must not serve stale descendants.
        grandchild = TenantGroup.objects.create(name="Grandchild", slug="tree-grandchild", parent=child)
        invalidate_authorization_topology()
        self.assertEqual(
            get_descendant_tenant_group_ids(self.root.pk, live_only=True),
            {self.root.pk, child.pk, grandchild.pk},
        )
        self.assertEqual(get_descendant_tenant_group_ids(None), set())
        self.assertEqual(get_ancestor_tenant_group_ids(None), set())


class SCIMListQueryCountTests(TestCase):
    """SCIM User and Group list endpoints must stay constant-query as cardinality grows."""

    def setUp(self):
        from django.utils import timezone

        self.tenant = Tenant.objects.create(name="SCIM Perf Tenant", slug="scim-perf")
        self.admin = User.objects.create_user(username="scim_perf_admin", email="admin@scim.test", password="pw")
        self.admin_role = Role.objects.create(
            tenant=self.tenant,
            name="SCIM Admin",
            permissions=["organization.change_membership", "users.view_usergroup"],
        )
        grant(self.admin, self.tenant, self.admin_role)
        self.token = Token.objects.create(
            user=self.admin,
            tenant=self.tenant,
            expires=timezone.now() + timezone.timedelta(days=1),
        )
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {self.token.key}"}
        self.member_role = Role.objects.create(
            tenant=self.tenant,
            name="SCIM Member",
            permissions=["assets.view_asset"],
        )

    def _add_scim_user_and_group(self, index: int):
        from django.contrib.contenttypes.models import ContentType

        from core.models import ObjectChange
        from users.models import GroupMembership, UserGroup

        user = User.objects.create_user(
            username=f"scim_u_{index}",
            email=f"u{index}@scim.test",
            password="pw",
        )
        membership = grant(user, self.tenant, self.member_role).membership
        group = UserGroup.objects.create(tenant=self.tenant, name=f"SCIM Group {index}")
        GroupMembership.objects.create(user_group=group, membership=membership)
        ObjectChange.objects.create(
            changed_object_type=ContentType.objects.get_for_model(User),
            changed_object_id=user.pk,
            object_repr=str(user),
            action="create",
            request_id=uuid.uuid4(),
            tenant=self.tenant,
        )
        return user, group

    def _measure_scim_get(self, path: str):
        self.assertEqual(self.client.get(path, **self.headers).status_code, 200)  # warm caches
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(path, **self.headers)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response.json()

    def test_scim_user_and_group_lists_are_constant_query(self):
        for i in range(2):
            self._add_scim_user_and_group(i)

        users_url = f"/api/tenants/{self.tenant.slug}/scim/v2/Users"
        groups_url = f"/api/tenants/{self.tenant.slug}/scim/v2/Groups"

        small_user_q, small_users = self._measure_scim_get(users_url)
        small_group_q, small_groups = self._measure_scim_get(groups_url)
        self.assertGreaterEqual(len(small_users["Resources"]), 3)
        self.assertEqual(len(small_groups["Resources"]), 2)
        self.assertTrue(any(r["groups"] for r in small_users["Resources"]))
        self.assertTrue(all(r["members"] for r in small_groups["Resources"]))

        for i in range(2, 8):
            self._add_scim_user_and_group(i)

        large_user_q, large_users = self._measure_scim_get(users_url)
        large_group_q, large_groups = self._measure_scim_get(groups_url)
        self.assertGreaterEqual(len(large_users["Resources"]), 9)
        self.assertEqual(len(large_groups["Resources"]), 8)
        self.assertEqual(
            small_user_q,
            large_user_q,
            f"SCIM Users list queries grew with user count ({small_user_q} -> {large_user_q})",
        )
        self.assertEqual(
            small_group_q,
            large_group_q,
            f"SCIM Groups list queries grew with group count ({small_group_q} -> {large_group_q})",
        )

    def test_scim_list_serializers_cover_unprefetched_empty_and_no_tenant_paths(self):
        from users.api.scim.serializers import SCIMGroupSerializer, SCIMUserSerializer

        user, _group = self._add_scim_user_and_group(99)
        self.assertEqual(SCIMUserSerializer([], many=True, context={"tenant": self.tenant}).data, [])
        self.assertEqual(SCIMGroupSerializer([], many=True, context={}).data, [])

        # Unprefetched user list (no _scim_memberships attr) batch-loads memberships cleanly.
        fresh_users = list(User.objects.filter(pk=user.pk))
        with_tenant = SCIMUserSerializer(fresh_users, many=True, context={"tenant": self.tenant}).data
        self.assertEqual(len(with_tenant), 1)
        self.assertEqual(len(with_tenant[0]["groups"]), 1)

        # Provider / tenantless context skips tenant membership and group lookups cleanly.
        without_tenant = SCIMUserSerializer(list(User.objects.filter(pk=user.pk)), many=True, context={}).data
        self.assertEqual(len(without_tenant), 1)
        self.assertEqual(without_tenant[0]["groups"], [])


class RoleChangeSignalQueryCountTests(TestCase):
    """Saving a Role invalidates granted users in constant queries without discarding prefetches."""

    def test_role_save_cache_invalidation_is_constant_in_grant_count(self):
        from organization.models import RoleGrant
        from users.models import GroupMembership, UserGroup

        tenant = Tenant.objects.create(name="Signal Perf Tenant", slug="signal-perf")
        role = Role.objects.create(tenant=tenant, name="Shared Role", permissions=["assets.view_asset"])

        def add_grants(start: int, end: int):
            users = []
            for i in range(start, end):
                direct_user = User.objects.create_user(username=f"sig_direct_{i}", password="pw")
                grant(direct_user, tenant, role)
                group_user = User.objects.create_user(username=f"sig_group_{i}", password="pw")
                membership = grant(
                    group_user,
                    tenant,
                    Role.objects.create(tenant=tenant, name=f"Aux {i}", permissions=[]),
                ).membership
                ug = UserGroup.objects.create(tenant=tenant, name=f"Sig UG {i}")
                GroupMembership.objects.create(user_group=ug, membership=membership)
                RoleGrant.objects.create(user_group=ug, role=role)
                users.extend([direct_user, group_user])
            return users

        add_grants(0, 2)
        with CaptureQueriesContext(connection) as small_ctx:
            role.description = "v1"
            role.save(update_fields=["description"])
        small_queries = len(small_ctx.captured_queries)

        add_grants(2, 8)
        with CaptureQueriesContext(connection) as large_ctx:
            role.description = "v2"
            role.save(update_fields=["description"])
        large_queries = len(large_ctx.captured_queries)

        self.assertEqual(
            small_queries,
            large_queries,
            f"Role post_save invalidation queries scaled with grant count ({small_queries} -> {large_queries})",
        )
