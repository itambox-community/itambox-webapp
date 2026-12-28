"""Regression tests for the boosted-navigation base-template contract.

``<body>`` carries ``hx-boost="true"`` with ``hx-target="#page-content-wrapper"``
(``templates/base.html``). A boosted navigation therefore swaps the *entire*
response into ``#page-content-wrapper``. The platform contract for this is
``itambox.context_processors.base_template_processor``: boosted main-swap
requests (and generic views via ``BaseHTMXView``) resolve
``base_template = "base_htmx.html"``, and every page template must extend
``{% extends base_template|default:"layout.html" %}`` so the boosted response
is only the content fragment while a direct load renders the full layout.

Templates that hard-code ``{% extends "layout.html" %}`` ignore that contract:
the full HTML document is nested inside ``#page-content-wrapper`` on boosted
navigation, which duplicates the footer/sidebar mid-page, overflows
horizontally and leaves the title/toasts stale. This module pins the contract
for the sixteen templates that previously hard-coded the extends, across the
admin/integration views, definition management, disposal cancellation, bulk
receiving, the tenant access report and the resource-grant expiry runs.

Each view is exercised twice: a direct load must render the full document
(``<html>`` + sidebar ``<aside>``, no out-of-band swaps), and a boosted
main-swap request (``HX-Request``/``HX-Boosted``/``HX-Target:
page-content-wrapper``) must render only the fragment (OOB title/message
swaps, ``#page-body-main``, no ``<html>``/``<aside>``), in both cases
containing the page's own content.

Note on coverage: every fixed template is exercised through at least one view
that renders it. Three definition views (``ChoiceSetCreateView``,
``ChoiceCreateView``, ``ChoiceSetRetireView``) currently fail with a 500 on
unmodified ``main`` for reasons unrelated to this contract (a plain
``forms.Form`` receiving the ``instance`` kwarg from ``CreateView``, and a
failing filter argument in ``retire_form.html``); their templates are covered
through the sibling edit/retire views that share them, and the 500s are
tracked separately.
"""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from assets.models import Asset, AssetRequest, AssetType, Manufacturer, StatusLabel
from assets.services import dispose_asset
from assets.services.requests import RequestStatusChoices
from core import config_store
from core.models import TenantIntegrationConfig
from core.tests.mixins import TenantTestMixin
from extras.models import CustomFieldChoice, CustomFieldChoiceSet
from organization.models import TenantResourceGrantExpiryRun

User = get_user_model()

BOOSTED_HEADERS = {
    "HTTP_HX_REQUEST": "true",
    "HTTP_HX_BOOSTED": "true",
    "HTTP_HX_TARGET": "page-content-wrapper",
}

INTEGRATION_PERMS = [
    "core.view_tenantintegrationconfig",
    "core.change_tenantintegrationconfig",
    "core.delete_tenantintegrationconfig",
    "organization.view_tenant",
]

DISPOSAL_PERMS = [
    "assets.view_asset",
    "assets.change_asset",
    "assets.dispose_asset",
]

OIDC_PAYLOAD = {
    "OIDC_RP_CLIENT_ID": "itambox",
    "OIDC_RP_CLIENT_SECRET": "super-secret-value",
    "OIDC_OP_ISSUER": "https://idp.example.com/",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://idp.example.com/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://idp.example.com/token",
    "OIDC_OP_USER_ENDPOINT": "https://idp.example.com/userinfo",
    "OIDC_RP_SIGN_ALGO": "RS256",
    "OIDC_RP_SCOPES": "openid email profile",
}


class BoostedLayoutAssertions:
    """Shared assertions for the full-layout vs. boosted-fragment contract."""

    def assert_full_layout(self, response, marker):
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("<html", content, "a direct load must render the full HTML document")
        self.assertIn("<aside", content, "a direct load must render the sidebar")
        self.assertNotIn('hx-swap-oob="true"', content, "a direct load must not emit out-of-band swaps")
        self.assertIn(marker, content)

    def assert_boosted_fragment(self, response, marker):
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn("<html", content, "a boosted swap must not nest a full HTML document")
        self.assertNotIn("<aside", content, "a boosted swap must not re-render the sidebar")
        self.assertIn('hx-swap-oob="true"', content, "the fragment must carry the OOB title/message swaps")
        self.assertIn('id="page-body-main"', content)
        self.assertIn(marker, content)

    def check_direct_and_boosted_get(self, url, marker):
        self.assert_full_layout(self.client.get(url), marker)
        self.assert_boosted_fragment(self.client.get(url, **BOOSTED_HEADERS), marker)


class IntegrationOverviewBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """``organization/integrations/overview.html`` (admin integration overview)."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=INTEGRATION_PERMS)
        self.client_login_to_tenant(self.tenant_user, self.tenant, role_permissions=INTEGRATION_PERMS)

    def test_overview_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("organization:integration_overview"),
            "Tenant Integrations",
        )


class TenantIntegrationConfigBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """The per-tenant integration config pages (detail/form/confirm_delete)."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=INTEGRATION_PERMS)
        self.client_login_to_tenant(self.tenant_user, self.tenant, role_permissions=INTEGRATION_PERMS)

    def _url(self, name):
        return reverse(
            f"organization:{name}",
            kwargs={"pk": self.tenant.pk, "config_type": "oidc"},
        )

    def _create_oidc_row(self):
        """A saved UI-managed OIDC row, written through the model contract."""
        settings_data, secrets = config_store.split_secrets(config_store.CONFIG_OIDC, dict(OIDC_PAYLOAD))
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_OIDC,
            settings_data=settings_data,
        )
        row.set_secrets(secrets)
        row.save()
        return row

    def test_detail_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            self._url("tenant_integration_config_detail"), "Authentication & Integrations"
        )

    def test_edit_form_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(self._url("tenant_integration_config_edit"), "Authentication & Integrations")

    def test_confirm_delete_renders_full_layout_directly_and_fragment_when_boosted(self):
        self._create_oidc_row()
        self.check_direct_and_boosted_get(
            self._url("tenant_integration_config_delete"), "Authentication & Integrations"
        )


class IntegrationAutoApprovalBoostedTests(BoostedLayoutAssertions, TestCase):
    """``core/integration_auto_approval.html`` (superuser-only admin page)."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="root-boosted", email="root-boosted@example.com", password="password"
        )
        self.client.force_login(self.superuser)

    def test_auto_approval_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("integration_auto_approval"),
            "Requisition Auto-Approval",
        )


class TenantAccessReportBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """``organization/tenants/who_has_access.html`` (per-tenant access audit)."""

    def setUp(self):
        self.setup_tenant_context(
            name="Alpha",
            slug="alpha",
            permissions=["organization.view_membership", "organization.view_tenant"],
        )
        self.client_login_to_tenant(
            self.tenant_user,
            self.tenant,
            role_permissions=["organization.view_membership", "organization.view_tenant"],
        )

    def test_access_report_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("organization:tenant_access", kwargs={"pk": self.tenant.pk}),
            "Who Has Access",
        )


class ResourceGrantExpiryRunBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """The resource-grant expiry run list/detail pages."""

    PERMS = ["organization.view_tenantresourcegrant"]

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=self.PERMS)
        cutoff = timezone.now()
        self.run = TenantResourceGrantExpiryRun._base_manager.create(
            tenant=self.tenant,
            schedule_slot=cutoff.replace(minute=0, second=0, microsecond=0),
            cutoff=cutoff,
            dispatch_stale_at=cutoff + timezone.timedelta(minutes=1),
        )
        self.client_login_to_tenant(self.tenant_user, self.tenant, role_permissions=self.PERMS)

    def test_run_list_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("organization:tenantresourcegrantexpiryrun_list"),
            "Resource grant expiry runs",
        )

    def test_run_detail_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("organization:tenantresourcegrantexpiryrun_detail", kwargs={"pk": self.run.pk}),
            "Resource grant expiry run",
        )


class DefinitionViewsBoostedTests(BoostedLayoutAssertions, TestCase):
    """The extras definition-management pages (choice sets, choices, translations).

    A superuser passes every definition permission mixin (platform-level
    override), mirroring the existing definition admin test suites. The choice
    set is ``management_kind="local"`` (the model default) so the local
    mutation views accept it.

    ``choice_set_form.html`` and ``choice_form.html`` are covered through the
    update views; ``retire_form.html`` through ``ChoiceRetireView``. The
    create views and ``ChoiceSetRetireView`` currently 500 on unmodified
    ``main`` for unrelated reasons (see the module docstring) and are tracked
    in a separate issue.
    """

    @classmethod
    def setUpTestData(cls):
        cls.operator = User.objects.create_superuser(
            username="boosted-operator", email="boosted-operator@example.com", password="password"
        )
        cls.choice_set = CustomFieldChoiceSet.objects.create(
            namespace="local",
            slug="boosted-modes",
            label="Boosted modes",
        )
        cls.choice = CustomFieldChoice.objects.create(
            choice_set=cls.choice_set,
            key="compact",
            label="Compact",
            position=10,
        )

    def setUp(self):
        self.client.force_login(self.operator)

    def test_choice_set_list(self):
        self.check_direct_and_boosted_get(reverse("extras:definition_choice_set_list"), "Choice sets")

    def test_choice_set_detail(self):
        self.check_direct_and_boosted_get(
            reverse("extras:definition_choice_set_detail", kwargs={"pk": self.choice_set.pk}),
            "Boosted modes",
        )

    def test_choice_set_edit(self):
        self.check_direct_and_boosted_get(
            reverse("extras:definition_choice_set_edit", kwargs={"pk": self.choice_set.pk}),
            "Edit choice set",
        )

    def test_choice_edit(self):
        self.check_direct_and_boosted_get(
            reverse(
                "extras:definition_choice_edit",
                kwargs={"choice_set_pk": self.choice_set.pk, "pk": self.choice.pk},
            ),
            "Edit choice",
        )

    def test_choice_retire(self):
        self.check_direct_and_boosted_get(
            reverse(
                "extras:definition_choice_retire",
                kwargs={"choice_set_pk": self.choice_set.pk, "pk": self.choice.pk},
            ),
            "Retire choice",
        )

    def test_translation_edit(self):
        self.check_direct_and_boosted_get(
            reverse(
                "extras:definition_translation_edit",
                kwargs={"kind": "choice", "pk": self.choice.pk, "locale": "de"},
            ),
            "translation",
        )


class AssetDisposalCancelBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """``assets/assetdisposal_cancel.html`` (disposal cancellation form)."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=DISPOSAL_PERMS)
        # Status labels are created explicitly (mirroring test_disposal_cancellation.py):
        # the tests must not depend on migration-seeded reference data, which a
        # parallel-lane database flush can remove.
        self.deployable = baker.make(StatusLabel, type="deployable", name="Deployable")
        baker.make(StatusLabel, type="archived", name="Archived")
        baker.make(StatusLabel, type="pending", name="Pending")
        self.asset = baker.make(Asset, name="Boosted Laptop", status=self.deployable, tenant=self.tenant)
        self.disposal = dispose_asset(
            asset=self.asset,
            disposal_method="recycle",
            disposal_date=datetime.date(2026, 6, 2),
            user=self.tenant_user,
        )
        self.client_login_to_tenant(self.tenant_user, self.tenant, role_permissions=DISPOSAL_PERMS)

    def test_cancel_form_renders_full_layout_directly_and_fragment_when_boosted(self):
        self.check_direct_and_boosted_get(
            reverse("assets:assetdisposal_cancel", kwargs={"pk": self.disposal.pk}),
            "Cancel disposal",
        )


class RequestBulkReceiveBoostedTests(BoostedLayoutAssertions, TenantTestMixin, TestCase):
    """``assets/requests/bulk_receive.html`` (bulk stock receipt formset).

    The formset page is rendered on POST (a plain GET redirects to the request
    list); the toolbar form that opens it lives on a boosted page, so the POST
    can arrive with boosted headers. Both variants must honor the contract.
    """

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha")
        self.superuser = User.objects.create_superuser(
            username="root-bulk", email="root-bulk@example.com", password="password"
        )
        # Explicit deployable label: the formset initial data resolves the
        # deployable status, and the test must not depend on seeded reference data.
        baker.make(StatusLabel, type="deployable", name="Deployable")
        manufacturer = Manufacturer.objects.create(name="Boosted Mfg", slug="boosted-mfg")
        self.asset_type = AssetType.objects.create(
            manufacturer=manufacturer,
            model="Boosted Laptop",
            slug="boosted-laptop",
            requestable=True,
        )
        self.request_row = AssetRequest.objects.create(
            requester=self.tenant_user,
            asset_type=self.asset_type,
            status=RequestStatusChoices.APPROVED,
            tenant=self.tenant,
        )
        self.client.force_login(self.superuser)
        session = self.client.session
        session["active_tenant_id"] = self.tenant.pk
        session.save()
        self.set_active_tenant(self.tenant)
        self.url = reverse("assets:request_bulk_receive")

    def test_bulk_receive_renders_full_layout_directly_and_fragment_when_boosted(self):
        payload = {"pk": [self.request_row.pk]}
        self.assert_full_layout(self.client.post(self.url, payload), "Bulk Stock Receipt")
        self.assert_boosted_fragment(self.client.post(self.url, payload, **BOOSTED_HEADERS), "Bulk Stock Receipt")
