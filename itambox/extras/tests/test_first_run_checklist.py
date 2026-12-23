"""Tests for the dismissible first-run setup checklist on the dashboard."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from assets.models import Asset, AssetType, Category, Manufacturer, StatusLabel
from core.tests.mixins import grant
from extras.dashboard.checklist import build_first_run_checklist
from organization.models import Location, Role, Site, Tenant
from users.models import UserPreference

User = get_user_model()


class FirstRunChecklistFreshInstallTests(TestCase):
    def setUp(self):
        # Migrations seed base status labels and categories; clear them so this
        # class exercises the truly empty first-run state.
        StatusLabel.all_objects.all().delete()
        Category.all_objects.all().delete()
        self.superuser = User.objects.create_superuser(
            username="root",
            email="root@example.com",
            password="password",
        )

    def test_fresh_install_superuser_sees_checklist_with_all_actions(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="first-run-checklist"')
        self.assertContains(response, "First-run setup checklist")
        self.assertContains(response, "0 of 3 required steps completed")
        self.assertContains(response, "Create your first tenant")
        self.assertContains(response, "Review base status labels &amp; categories")
        self.assertContains(response, "Add your first location")
        self.assertContains(response, "Import existing assets (optional: CSV or Snipe-IT)")

        self.assertContains(response, reverse("organization:tenant_create"))
        self.assertContains(response, reverse("assets:statuslabel_list"))
        self.assertContains(response, reverse("assets:category_list"))
        self.assertContains(response, reverse("organization:location_create"))
        self.assertContains(
            response,
            reverse("generic_import", kwargs={"app_label": "assets", "model_name": "asset"}),
        )
        self.assertContains(response, "/static/docs/integration/migrate-from-snipe-it.html")

        self.assertContains(response, reverse("extras:dashboard_checklist_dismiss"))
        self.assertContains(response, 'hx-post="%s"' % reverse("extras:dashboard_checklist_dismiss"))
        self.assertContains(response, 'hx-target="#first-run-checklist"')
        self.assertContains(response, 'hx-swap="outerHTML"')
        self.assertContains(response, "csrfmiddlewaretoken")

    def test_non_superuser_never_sees_checklist(self):
        tenant = Tenant.objects.create(name="Acme", slug="acme")
        member = User.objects.create_user(username="member", password="password")
        role = Role.objects.create(tenant=tenant, name="Member", permissions=[])
        grant(member, tenant, role)

        self.client.force_login(member)
        session = self.client.session
        session["active_tenant_id"] = tenant.pk
        session.save()

        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="first-run-checklist"')
        self.assertNotContains(response, "First-run setup checklist")

        checklist = build_first_run_checklist(member)
        self.assertFalse(checklist["show"])


class FirstRunChecklistCompletionTests(TestCase):
    def setUp(self):
        # Start from an empty catalogue so each step transition is explicit.
        StatusLabel.all_objects.all().delete()
        Category.all_objects.all().delete()
        self.superuser = User.objects.create_superuser(
            username="root",
            email="root@example.com",
            password="password",
        )
        self.tenant = Tenant.objects.create(name="Acme", slug="acme")

    def _create_catalog(self):
        self.status = StatusLabel.objects.create(name="Deployable", slug="deployable", type="deployable")
        self.category = Category.objects.create(name="Computers", slug="computers", applies_to={"asset": True})

    def _create_location(self):
        self.site = Site.objects.create(name="HQ", slug="hq", tenant=self.tenant)
        self.location = Location.objects.create(name="Office", slug="office", site=self.site, tenant=self.tenant)

    def _create_asset(self):
        self.manufacturer = Manufacturer.objects.create(name="Acme", slug="acme-mfr")
        self.asset_type = AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="Laptop",
            slug="laptop",
            category=self.category,
        )
        self.asset = Asset.objects.create(
            name="Laptop 1",
            asset_tag="LAP-1",
            serial_number="SN-1",
            asset_type=self.asset_type,
            status=self.status,
            location=self.location,
            tenant=self.tenant,
        )

    def _step(self, checklist, key):
        return next(step for step in checklist["steps"] if step["key"] == key)

    def test_progress_tracks_each_required_and_optional_step(self):
        # The tenant already exists; catalog and location are still missing.
        checklist = build_first_run_checklist(self.superuser)
        self.assertTrue(checklist["show"])
        self.assertEqual(checklist["required_completed"], 1)
        self.assertEqual(checklist["required_total"], 3)
        self.assertTrue(self._step(checklist, "tenant")["completed"])
        self.assertFalse(self._step(checklist, "catalog")["completed"])
        self.assertFalse(self._step(checklist, "location")["completed"])
        self.assertFalse(self._step(checklist, "assets")["completed"])

        # A status label alone does not complete the catalog step; both status
        # labels and categories are required.
        self.status = StatusLabel.objects.create(name="Deployable", slug="deployable", type="deployable")
        checklist = build_first_run_checklist(self.superuser)
        self.assertFalse(self._step(checklist, "catalog")["completed"])
        self.assertEqual(checklist["required_completed"], 1)

        self.category = Category.objects.create(name="Computers", slug="computers", applies_to={"asset": True})
        checklist = build_first_run_checklist(self.superuser)
        self.assertTrue(self._step(checklist, "catalog")["completed"])
        self.assertEqual(checklist["required_completed"], 2)

        self._create_location()
        checklist = build_first_run_checklist(self.superuser)
        self.assertTrue(self._step(checklist, "location")["completed"])
        self.assertEqual(checklist["required_completed"], 3)
        self.assertTrue(checklist["show"])

        self._create_asset()
        checklist = build_first_run_checklist(self.superuser)
        self.assertTrue(self._step(checklist, "assets")["completed"])
        self.assertFalse(checklist["show"])

    def test_required_steps_done_but_no_assets_still_shows_checklist(self):
        self._create_catalog()
        self._create_location()

        self.client.force_login(self.superuser)
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="first-run-checklist"')
        self.assertContains(response, "3 of 3 required steps completed")
        self.assertContains(response, "Import existing assets (optional: CSV or Snipe-IT)")

    def test_already_populated_instance_hides_checklist(self):
        self._create_catalog()
        self._create_location()
        self._create_asset()

        self.client.force_login(self.superuser)
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="first-run-checklist"')
        self.assertNotContains(response, "First-run setup checklist")


class FirstRunChecklistDismissTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="root",
            email="root@example.com",
            password="password",
        )
        self.tenant = Tenant.objects.create(name="Acme", slug="acme")
        self.member = User.objects.create_user(username="member", password="password")
        role = Role.objects.create(tenant=self.tenant, name="Member", permissions=[])
        grant(self.member, self.tenant, role)
        self.url = reverse("extras:dashboard_checklist_dismiss")

    def test_htmx_dismiss_returns_empty_200_and_persists(self):
        self.client.force_login(self.superuser)

        response = self.client.post(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        preference = UserPreference.objects.get(user=self.superuser)
        self.assertIs(preference.data["first_run_checklist_dismissed"], True)

        dashboard_response = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard_response, 'id="first-run-checklist"')

    def test_standard_dismiss_redirects_to_dashboard(self):
        self.client.force_login(self.superuser)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("dashboard"))
        preference = UserPreference.objects.get(user=self.superuser)
        self.assertIs(preference.data["first_run_checklist_dismissed"], True)

    def test_dismiss_preserves_existing_user_preferences(self):
        UserPreference.objects.create(
            user=self.superuser,
            data={"theme": {"theme": "dark"}},
        )
        self.client.force_login(self.superuser)

        self.client.post(self.url)

        preference = UserPreference.objects.get(user=self.superuser)
        self.assertEqual(preference.data["theme"], {"theme": "dark"})
        self.assertIs(preference.data["first_run_checklist_dismissed"], True)

    def test_non_superuser_gets_forbidden(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserPreference.objects.filter(user=self.member).exists())

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(UserPreference.objects.exists())

    def test_get_is_not_allowed(self):
        self.client.force_login(self.superuser)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 405)
