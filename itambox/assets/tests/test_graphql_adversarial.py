import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from assets import schema as assets_schema
from assets.graphql_specifications import integration as graphql_integration
from assets.models import Asset, AssetRole, AssetType, Category, Manufacturer, StatusLabel
from core.context import get_current_membership, get_current_tenant
from core.tenant_access import override_tenant_access_policy
from core.tests.mixins import grant
from licenses.models import License
from organization.models import Location, Membership, Role, Site, Tenant, TenantGroup
from software.models import Software
from users.models import Token

User = get_user_model()
EXPECTED_AUTHENTICATION_FAILURE = {"errors": [{"message": "Authentication failed"}]}


class _FailingTenantAccessPolicy:
    @staticmethod
    def accessible_tenant_ids(_user):
        raise ImproperlyConfigured("tenant access policy provider is not configured")


class GraphQLAdversarialTestCase(TestCase):
    def setUp(self):
        # Create users
        self.admin_user = User.objects.create_superuser(
            username="admin_user", email="admin@example.com", password="password123"
        )
        self.staff_a = User.objects.create_user(username="staff_a", email="staff_a@example.com", password="password123")
        self.staff_b = User.objects.create_user(username="staff_b", email="staff_b@example.com", password="password123")

        # Tenants
        self.tenant_group = TenantGroup.objects.create(name="HQ Group", slug="hq-group")
        self.tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a", group=self.tenant_group)
        self.tenant_b = Tenant.objects.create(name="Tenant B", slug="tenant-b", group=self.tenant_group)

        # Site
        self.site = Site.objects.create(name="HQ Site", slug="hq-site")

        # Associate staff with Tenant membership/roles
        self.role_admin_a = Role.objects.create(
            tenant=self.tenant_a,
            name="Admin Role A",
            permissions=[
                "assets.view_asset",
                "assets.add_asset",
                "assets.change_asset",
                "assets.delete_asset",
                "software.view_software",
                "software.add_software",
                "software.change_software",
                "software.delete_software",
                "licenses.view_license",
                "licenses.add_license",
                "licenses.change_license",
                "licenses.delete_license",
            ],
        )
        self.role_admin_b = Role.objects.create(
            tenant=self.tenant_b,
            name="Admin Role B",
            permissions=[
                "assets.view_asset",
                "assets.add_asset",
                "assets.change_asset",
                "assets.delete_asset",
                "software.view_software",
                "software.add_software",
                "software.change_software",
                "software.delete_software",
                "licenses.view_license",
                "licenses.add_license",
                "licenses.change_license",
                "licenses.delete_license",
            ],
        )
        self.assignment_a = grant(self.staff_a, self.tenant_a, self.role_admin_a)
        self.membership_a = self.assignment_a.membership
        self.assignment_b = grant(self.staff_b, self.tenant_b, self.role_admin_b)
        self.membership_b = self.assignment_b.membership

        # Grant general Django permissions to staff users
        for user in [self.staff_a, self.staff_b]:
            for app, model in [
                ("assets", "asset"),
                ("software", "software"),
                ("licenses", "license"),
            ]:
                ct = ContentType.objects.get(app_label=app, model=model)
                for action in ["view", "add", "change", "delete"]:
                    codename = f"{action}_{model}"
                    try:
                        perm = Permission.objects.get(codename=codename, content_type=ct)
                        user.user_permissions.add(perm)
                    except Permission.DoesNotExist:
                        pass

        # Create Tokens
        self.token_a = Token.objects.create(user=self.staff_a, tenant=self.tenant_a)
        self.token_b = Token.objects.create(user=self.staff_b, tenant=self.tenant_b)

        # Setup base objects
        self.manufacturer = Manufacturer.objects.create(name="Dell", slug="dell")
        self.asset_role = AssetRole.objects.create(name="Laptop", slug="laptop")
        self.status = StatusLabel.objects.create(name="Ready", slug="ready", type=StatusLabel.TYPE_DEPLOYABLE)
        self.asset_type = AssetType.objects.create(
            manufacturer=self.manufacturer, model="Latitude 5540", slug="latitude-5540"
        )
        self.category = Category.objects.create(
            name="Laptop Cat",
            slug="laptop-cat",
            applies_to={"asset": True, "accessory": True, "component": True, "consumable": True},
        )

        # Tenant A objects
        self.location_a = Location.objects.create(
            name="Office A", slug="office-a", tenant=self.tenant_a, site=self.site
        )
        self.asset_a = Asset.objects.create(
            name="Laptop A",
            asset_tag="TAG-A",
            asset_type=self.asset_type,
            status=self.status,
            tenant=self.tenant_a,
            location=self.location_a,
        )
        self.software = Software.objects.create(name="Slack", manufacturer=self.manufacturer)
        self.license_a = License.objects.create(
            name="Slack Entitlement A", software=self.software, tenant=self.tenant_a, seats=5
        )

        # Tenant B objects
        self.location_b = Location.objects.create(
            name="Office B", slug="office-b", tenant=self.tenant_b, site=self.site
        )
        self.asset_b = Asset.objects.create(
            name="Laptop B",
            asset_tag="TAG-B",
            asset_type=self.asset_type,
            status=self.status,
            tenant=self.tenant_b,
            location=self.location_b,
        )
        self.license_b = License.objects.create(
            name="Slack Entitlement B", software=self.software, tenant=self.tenant_b, seats=10
        )

        self.graphql_url = reverse("graphql")

    def _scope(self, tenant_id=None):
        tenant_id = self.tenant_a.pk if tenant_id is None else tenant_id
        return f"{{ mode: TENANT, tenantId: {json.dumps(str(tenant_id))} }}"

    def _assets_query(self, *, tenant_id=None, selection="name", arguments=""):
        suffix = f", {arguments}" if arguments else ""
        return f"{{ assets(requestedScope: {self._scope(tenant_id)}{suffix}) {{ {selection} }} }}"

    def _asset_query(self, asset_id, *, tenant_id=None, selection="name"):
        return (
            f"{{ asset(id: {json.dumps(str(asset_id))}, requestedScope: {self._scope(tenant_id)}) {{ {selection} }} }}"
        )

    # =========================================================================
    # 1. Query Parameters Tests (invalid limit, negative offset, large pages)
    # =========================================================================

    def test_negative_limit_returns_empty_or_fails(self):
        query = self._assets_query(arguments="limit: -5")
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        # Depending on resolver logic, negative slice is either empty or raises ValueError
        if "errors" in res_data:
            # If error is raised, it should handle it gracefully without traceback exposure
            self.assertIn("errors", res_data)
        else:
            self.assertEqual(len(res_data["data"]["assets"]), 0)

    def test_negative_offset_raises_error_gracefully(self):
        query = self._assets_query(arguments="offset: -1")
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        # Slicing with negative offset like qs[-1:] will raise ValueError in Django, check if handled gracefully
        self.assertIn("errors", res_data)

    def test_extremely_large_page_limit(self):
        query = self._assets_query(arguments="limit: 1000000")
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        self.assertNotIn("errors", res_data)
        self.assertLessEqual(len(res_data["data"]["assets"]), 1)

    # =========================================================================
    # 2. Malformed Queries (SQL Injection, syntax validation, depth limits)
    # =========================================================================

    def test_malformed_syntax_validation(self):
        query = "{ assets { name "
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertIn(response.status_code, [200, 400])
        res_data = response.json()
        self.assertIn("errors", res_data)
        self.assertIn("syntax", res_data["errors"][0]["message"].lower())

    def test_sql_injection_sort_by(self):
        # Query: sort_by parameter injection attempt
        query = self._assets_query(arguments='sort_by: "name; DROP TABLE assets_asset;"')
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertIn(response.status_code, [200, 400])
        res_data = response.json()
        # Django order_by checks fields, should raise FieldError / validation error
        self.assertIn("errors", res_data)

    def test_sql_injection_filter_parameters(self):
        # Query: filter parameters injection attempt
        query = self._assets_query(arguments="name: \"' OR '1'='1'\"")
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        self.assertNotIn("errors", res_data)
        # Should not return other tenant's assets
        self.assertEqual(len(res_data["data"]["assets"]), 0)

    def test_deep_query_depth_limit(self):
        # Construct a deep nested query if possible
        # Since Software is related to Manufacturer, and Manufacturer has software_products, etc.
        query = """
        {
          assets(requestedScope: SCOPE_PLACEHOLDER) {
            assetType {
              manufacturer {
                softwareProducts {
                  manufacturer {
                    softwareProducts {
                      name
                    }
                  }
                }
              }
            }
          }
        }
        """.replace("SCOPE_PLACEHOLDER", self._scope())
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        # Either succeeds safely within DB limits or returns schema fields correctly
        self.assertNotIn("errors", res_data)

    # =========================================================================
    # 3. Token Forgery (invalid auth formats, expired tokens, fake tokens)
    # =========================================================================

    def test_token_forgery_invalid_header_formats(self):
        query = self._assets_query()

        # Test case: Missing value
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Token",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), EXPECTED_AUTHENTICATION_FAILURE)

        # Test case: Too many values (space in key)
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key} extra",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), EXPECTED_AUTHENTICATION_FAILURE)

        # Test case: Wrong authentication scheme prefix
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 401)

    def test_token_forgery_expired_token(self):
        query = self._assets_query()
        expired_token = Token.objects.create(
            user=self.staff_a, tenant=self.tenant_a, expires=timezone.now() - timezone.timedelta(seconds=1)
        )
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {expired_token.key}",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), EXPECTED_AUTHENTICATION_FAILURE)

    def test_token_forgery_fake_or_nonexistent_token(self):
        query = self._assets_query()
        response = self.client.post(
            self.graphql_url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Token fakekey123456789012345678901234567890",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), EXPECTED_AUTHENTICATION_FAILURE)

    def test_tenant_access_configuration_failure_escapes_graphql_auth_boundary(self):
        query = self._assets_query()

        with override_tenant_access_policy(_FailingTenantAccessPolicy()):
            with self.assertRaisesMessage(
                ImproperlyConfigured,
                "tenant access policy provider is not configured",
            ):
                self.client.post(
                    self.graphql_url,
                    data=json.dumps({"query": query}),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
                )

    # =========================================================================
    # 4. Cross-Tenant Data Modification (attempting mutations with foreign keys of other tenants, deleting other tenants' objects)
    # =========================================================================

    # =========================================================================
    # Family 7 — Cross-tenant read (query) probes with token auth
    # =========================================================================

    def test_graphql_token_tenant_wins_over_same_user_session_tenant(self):
        """A GraphQL token request stays pinned to tenant B after session middleware selected A."""
        membership_b = grant(self.staff_a, self.tenant_b, self.role_admin_b).membership
        token_b = Token.objects.create(user=self.staff_a, tenant=self.tenant_b)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()

        observed = {}
        original_resolve_read_scope = assets_schema.resolve_read_scope
        original_resolve_access_scope = graphql_integration.resolve_access_scope

        def capture_scope(info, requested_scope):
            observed["request_active_tenant"] = info.context.request.active_tenant
            observed["tenant_context"] = get_current_tenant()
            observed["request_active_membership"] = info.context.request.active_membership
            observed["membership_context"] = get_current_membership()
            observed["resolver_permission_boundary_reached"] = True
            return original_resolve_read_scope(info, requested_scope)

        def capture_access_scope(scope_request):
            observed["requested_scope_tenant"] = scope_request.selector.tenant_id
            observed["scope_permission_entrypoint_reached"] = True
            return original_resolve_access_scope(scope_request)

        with (
            patch.object(assets_schema, "resolve_read_scope", capture_scope),
            patch.object(graphql_integration, "resolve_access_scope", capture_access_scope),
        ):
            response = self.client.post(
                self.graphql_url,
                data=json.dumps({"query": self._assets_query(tenant_id=self.tenant_b.pk)}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Token {token_b.key}",
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("errors", payload)
        self.assertEqual({asset["name"] for asset in payload["data"]["assets"]}, {"Laptop B"})
        self.assertTrue(observed["resolver_permission_boundary_reached"])
        self.assertTrue(observed["scope_permission_entrypoint_reached"])
        self.assertEqual(observed["requested_scope_tenant"], self.tenant_b.pk)
        self.assertIs(observed["request_active_tenant"], observed["tenant_context"])
        self.assertEqual(observed["request_active_tenant"].pk, self.tenant_b.pk)
        self.assertEqual(observed["tenant_context"].pk, self.tenant_b.pk)
        self.assertIs(observed["request_active_membership"], observed["membership_context"])
        self.assertIsInstance(observed["request_active_membership"], Membership)
        self.assertEqual(observed["request_active_membership"].pk, membership_b.pk)
        self.assertEqual(observed["request_active_membership"].tenant_id, self.tenant_b.pk)

    def test_cross_tenant_query_asset_by_id_not_leaked(self):
        """Querying tenant B's asset by pk while authenticated as tenant A returns null."""
        # Pass switch_tenant so TenantMiddleware sets active_tenant = tenant_a
        url = self.graphql_url + f"?switch_tenant={self.tenant_a.pk}"
        query = self._asset_query(
            self.asset_b.id,
            tenant_id=self.tenant_a.pk,
            selection="id name assetTag",
        )
        response = self.client.post(
            url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        asset_data = (res_data.get("data") or {}).get("asset")
        self.assertIsNone(asset_data, f"Cross-tenant asset data leaked to tenant A user: {res_data}")

    def test_cross_tenant_query_assets_list_excludes_tenant_b(self):
        """Listing assets as tenant A must not include tenant B's asset."""
        url = self.graphql_url + f"?switch_tenant={self.tenant_a.pk}"
        query = self._assets_query(tenant_id=self.tenant_a.pk, selection="assetTag")
        response = self.client.post(
            url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.token_a.key}",
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        if res_data.get("data") and res_data["data"].get("assets"):
            tags = [a.get("assetTag") for a in res_data["data"]["assets"]]
            self.assertNotIn("TAG-B", tags, "Tenant B asset tag appeared in tenant A's asset list query")
