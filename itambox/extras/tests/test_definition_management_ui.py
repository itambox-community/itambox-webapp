from contextlib import contextmanager

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.urls import reverse

from core.context import override_current_tenant_scope, set_current_all_accessible
from core.tests.mixins import TenantTestMixin
from extras.definition_forms import ChoiceSetUpdateForm, ChoiceUpdateForm
from extras.definition_views import (
    ChoiceRetireView,
    ChoiceSetDetailView,
    ChoiceSetRetireView,
    ChoiceSetUpdateView,
    ChoiceUpdateView,
)
from extras.models import CustomField, CustomFieldChoice, CustomFieldChoiceSet
from organization.models import Tenant

User = get_user_model()


class DefinitionManagementUITests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(username="definition-ui-editor")
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.choice_set = CustomFieldChoiceSet.objects.create(
            namespace="local",
            slug="display-modes",
            label="Display modes",
        )
        self.first = CustomFieldChoice.objects.create(
            choice_set=self.choice_set,
            key="compact",
            label="Compact",
            position=10,
        )
        self.second = CustomFieldChoice.objects.create(
            choice_set=self.choice_set,
            key="detailed",
            label="Detailed",
            position=20,
        )

    def tearDown(self):
        with override_current_tenant_scope(None):
            pass
        super().tearDown()

    def _request(self, method, path, data=None):
        request = getattr(self.factory, method)(path, data=data or {})
        request.user = self.user
        request.active_tenant = None
        request.active_tenant_group = None
        return request

    @contextmanager
    def _global_configuration_scope(self):
        with override_current_tenant_scope(None):
            set_current_all_accessible(True)
            yield

    def test_update_forms_never_expose_identity_keys(self):
        choice_set_form = ChoiceSetUpdateForm(instance=self.choice_set)
        choice_form = ChoiceUpdateForm(instance=self.first)

        self.assertNotIn("namespace", choice_set_form.fields)
        self.assertNotIn("slug", choice_set_form.fields)
        self.assertNotIn("key", choice_form.fields)

    def test_choice_update_rejects_stale_revision_and_keeps_key(self):
        request = self._request(
            "post",
            f"/choice-sets/{self.choice_set.pk}/choices/{self.first.pk}/edit/",
            {"label": "Compact view", "position": "30", "expected_resource_revision": "stale"},
        )
        with self._global_configuration_scope():
            response = ChoiceUpdateView.as_view()(request, choice_set_pk=self.choice_set.pk, pk=self.first.pk)

        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.key, "compact")
        self.assertEqual(self.first.label, "Compact")

    def test_choice_update_changes_label_and_presentation_position_only(self):
        request = self._request(
            "post",
            f"/choice-sets/{self.choice_set.pk}/choices/{self.first.pk}/edit/",
            {
                "label": "Compact view",
                "position": "30",
                "expected_resource_revision": "placeholder",
            },
        )
        with self._global_configuration_scope():
            revision = ChoiceUpdateView.current_revision(self.first)
            request.POST = request.POST.copy()
            request.POST["expected_resource_revision"] = revision
            response = ChoiceUpdateView.as_view()(request, choice_set_pk=self.choice_set.pk, pk=self.first.pk)

        self.assertEqual(response.status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual((self.first.key, self.first.label, self.first.position), ("compact", "Compact view", 30))

    def test_core_choice_set_is_read_only_for_browser_mutation(self):
        core = CustomFieldChoiceSet.objects.create(
            namespace="itambox",
            slug="core-modes",
            label="Core modes",
            management_kind=CustomFieldChoiceSet.MANAGEMENT_CORE,
        )
        request = self._request(
            "post",
            f"/choice-sets/{core.pk}/edit/",
            {"label": "Tampered", "expected_resource_revision": ChoiceSetUpdateView.current_revision(core)},
        )
        with self._global_configuration_scope():
            with self.assertRaises(PermissionDenied):
                ChoiceSetUpdateView.as_view()(request, pk=core.pk)
        core.refresh_from_db()
        self.assertEqual(core.label, "Core modes")

    def test_nested_choice_update_and_retire_bind_to_requested_parent(self):
        other_set = CustomFieldChoiceSet.objects.create(
            namespace="local",
            slug="other-display-modes",
            label="Other display modes",
        )
        update_request = self._request(
            "post",
            f"/choice-sets/{other_set.pk}/choices/{self.first.pk}/edit/",
            {
                "label": "Tampered",
                "position": "99",
                "expected_resource_revision": ChoiceUpdateView.current_revision(self.first),
            },
        )
        retire_request = self._request(
            "post",
            f"/choice-sets/{other_set.pk}/choices/{self.first.pk}/retire/",
            {
                "expected_resource_revision": ChoiceUpdateView.current_revision(self.first),
                "replacement_identity": "",
            },
        )
        with self._global_configuration_scope():
            with self.assertRaises(Http404):
                ChoiceUpdateView.as_view()(update_request, choice_set_pk=other_set.pk, pk=self.first.pk)
            with self.assertRaises(Http404):
                ChoiceRetireView.as_view()(retire_request, choice_set_pk=other_set.pk, pk=self.first.pk)

        self.first.refresh_from_db()
        self.assertEqual((self.first.key, self.first.label, self.first.position), ("compact", "Compact", 10))

    def test_unauthorized_nested_choice_requests_do_not_disclose_target_existence(self):
        tenant = Tenant.objects.create(name="Unauthorized scope", slug="unauthorized-definition-ui")
        limited_user = User.objects.create_user(username="definition-ui-unauthorized")
        for choice_pk in (self.first.pk, self.first.pk + 1000000):
            request = self._request(
                "post",
                f"/choice-sets/{self.choice_set.pk}/choices/{choice_pk}/edit/",
                {"label": "No access", "expected_resource_revision": "probe"},
            )
            request.user = limited_user
            request.active_tenant = tenant
            with override_current_tenant_scope(tenant):
                with self.assertRaises(PermissionDenied):
                    ChoiceUpdateView.as_view()(
                        request,
                        choice_set_pk=self.choice_set.pk,
                        pk=choice_pk,
                    )

    def test_tenant_limited_user_cannot_see_unscoped_usage_or_configure(self):
        tenant = Tenant.objects.create(name="Scoped tenant", slug="scoped-definition-ui")
        field = CustomField.objects.create(
            name="scoped_mode",
            namespace="local",
            label="Scoped mode",
            field_type=CustomField.FIELD_TYPE_SINGLE_SELECT,
            activation=CustomField.ACTIVATION_GLOBAL,
            choice_set=self.choice_set,
            max_values=1,
        )
        self.assertEqual(field.choice_set_id, self.choice_set.pk)
        limited_user = User.objects.create_user(username="definition-ui-limited")
        request = self._request("get", f"/choice-sets/{self.choice_set.pk}/")
        request.user = limited_user
        request.active_tenant = tenant
        with override_current_tenant_scope(tenant):
            view = ChoiceSetDetailView()
            view.request = request
            view.object = self.choice_set
            context = view.get_context_data(object=self.choice_set)
        self.assertFalse(context["show_usage_impact"])
        self.assertIsNone(context["usage_impact"])

        post = self._request(
            "post",
            f"/choice-sets/{self.choice_set.pk}/edit/",
            {
                "label": "No global edit",
                "expected_resource_revision": ChoiceSetUpdateView.current_revision(self.choice_set),
            },
        )
        post.user = limited_user
        post.active_tenant = tenant
        with override_current_tenant_scope(tenant):
            with self.assertRaises(PermissionDenied):
                ChoiceSetUpdateView.as_view()(post, pk=self.choice_set.pk)

    def test_retirement_uses_dependency_command_and_keeps_set_active_on_rejection(self):
        CustomField.objects.create(
            name="dependent_mode",
            namespace="local",
            label="Dependent mode",
            field_type=CustomField.FIELD_TYPE_SINGLE_SELECT,
            activation=CustomField.ACTIVATION_GLOBAL,
            choice_set=self.choice_set,
            max_values=1,
        )
        request = self._request(
            "post",
            f"/choice-sets/{self.choice_set.pk}/retire/",
            {
                "expected_resource_revision": ChoiceSetUpdateView.current_revision(self.choice_set),
                "replacement_identity": "",
            },
        )
        with self._global_configuration_scope():
            response = ChoiceSetRetireView.as_view()(request, pk=self.choice_set.pk)

        self.assertEqual(response.status_code, 200)
        response.render()
        self.assertIn(b"<code>local/display-modes</code>", response.content)
        self.choice_set.refresh_from_db()
        self.assertEqual(self.choice_set.lifecycle, CustomFieldChoiceSet.LIFECYCLE_ACTIVE)


class DefinitionManagementViewHttpTests(TenantTestMixin, TestCase):
    """End-to-end regression tests for the definition management views (#1316).

    These run through the full client stack (URL routing, middleware and
    template rendering) so HTTP 500 regressions in the views or their
    templates fail the test instead of passing silently.
    """

    @classmethod
    def setUpTestData(cls):
        cls.operator = User.objects.create_user(username="definition-http-operator", is_superuser=True)
        cls.choice_set = CustomFieldChoiceSet.objects.create(
            namespace="local",
            slug="display-modes",
            label="Display modes",
        )
        cls.first = CustomFieldChoice.objects.create(
            choice_set=cls.choice_set,
            key="compact",
            label="Compact",
            position=10,
        )

    def test_choice_set_create_view_renders_get_and_creates_via_post(self):
        self.client.force_login(self.operator)
        url = reverse("extras:definition_choice_set_add")

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'name="namespace"')
        self.assertContains(page, 'name="slug"')
        self.assertContains(page, 'name="label"')

        response = self.client.post(
            url,
            {"namespace": "local", "slug": "panel-densities", "label": "Panel densities"},
        )
        self.assertEqual(response.status_code, 302)
        created = CustomFieldChoiceSet.objects.get(namespace="local", slug="panel-densities")
        self.assertEqual(created.management_kind, CustomFieldChoiceSet.MANAGEMENT_LOCAL)
        self.assertEqual(created.label, "Panel densities")
        self.assertEqual(response.url, reverse("extras:definition_choice_set_detail", kwargs={"pk": created.pk}))

        self.setup_tenant_context(
            name="Limited Tenant",
            slug="limited-definition-http",
            permissions=["extras.view_customfieldchoiceset", "extras.add_customfieldchoiceset"],
        )
        self.client_login_to_tenant(self.tenant_user, self.tenant)
        # The add grant on a regular tenant must not authorize global catalogue
        # writes: only the provider tenant may create choice sets.
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.post(
            url,
            {"namespace": "local", "slug": "limited-panel-densities", "label": "Limited panel densities"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            CustomFieldChoiceSet.objects.filter(namespace="local", slug="limited-panel-densities").exists()
        )

    def test_choice_create_view_renders_get_and_creates_via_post(self):
        self.client.force_login(self.operator)
        url = reverse("extras:definition_choice_add", kwargs={"choice_set_pk": self.choice_set.pk})

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "<code>local/display-modes</code>")
        self.assertContains(page, 'name="key"')
        self.assertContains(page, 'name="label"')
        self.assertContains(page, 'name="position"')

        response = self.client.post(url, {"key": "spacious", "label": "Spacious", "position": 30})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("extras:definition_choice_set_detail", kwargs={"pk": self.choice_set.pk})
        )
        created = CustomFieldChoice.objects.get(choice_set=self.choice_set, key="spacious")
        self.assertEqual((created.label, created.position), ("Spacious", 30))

        core = CustomFieldChoiceSet.objects.create(
            namespace="itambox",
            slug="core-modes",
            label="Core modes",
            management_kind=CustomFieldChoiceSet.MANAGEMENT_CORE,
        )
        core_url = reverse("extras:definition_choice_add", kwargs={"choice_set_pk": core.pk})
        self.assertEqual(self.client.get(core_url).status_code, 403)

        outsider = User.objects.create_user(username="definition-http-outsider")
        self.client.force_login(outsider)
        for choice_set_pk in (self.choice_set.pk, self.choice_set.pk + 1000000):
            probe_url = reverse("extras:definition_choice_add", kwargs={"choice_set_pk": choice_set_pk})
            with self.subTest(choice_set_pk=choice_set_pk):
                self.assertEqual(self.client.get(probe_url).status_code, 403)
                self.assertEqual(
                    self.client.post(probe_url, {"key": "x", "label": "X", "position": 1}).status_code,
                    403,
                )

    def test_choice_set_retire_view_renders_get_and_rejected_post(self):
        CustomField.objects.create(
            name="dependent_mode",
            namespace="local",
            label="Dependent mode",
            field_type=CustomField.FIELD_TYPE_SINGLE_SELECT,
            activation=CustomField.ACTIVATION_GLOBAL,
            choice_set=self.choice_set,
            max_values=1,
        )
        self.client.force_login(self.operator)
        url = reverse("extras:definition_choice_set_retire", kwargs={"pk": self.choice_set.pk})

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "<code>local/display-modes</code>")

        response = self.client.post(
            url,
            {
                "expected_resource_revision": ChoiceSetRetireView.current_revision(self.choice_set),
                "replacement_identity": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<code>local/display-modes</code>")
        self.choice_set.refresh_from_db()
        self.assertEqual(self.choice_set.lifecycle, CustomFieldChoiceSet.LIFECYCLE_ACTIVE)

    def test_choice_retire_view_renders_get_unchanged(self):
        self.client.force_login(self.operator)
        url = reverse(
            "extras:definition_choice_retire",
            kwargs={"choice_set_pk": self.choice_set.pk, "pk": self.first.pk},
        )

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "<code>local/display-modes</code>")

        response = self.client.post(
            url,
            {
                "expected_resource_revision": ChoiceRetireView.current_revision(self.first),
                "replacement_identity": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("extras:definition_choice_set_detail", kwargs={"pk": self.choice_set.pk})
        )
        self.first.refresh_from_db()
        self.assertEqual(self.first.lifecycle, CustomFieldChoice.LIFECYCLE_DEPRECATED)
