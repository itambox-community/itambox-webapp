"""Actionable offboarding workflow tests (issue #1255)."""

from __future__ import annotations

import csv
import io
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from assets.models import Asset, AssetAssignment, Category, Manufacturer, StatusLabel, Supplier
from assets.services import checkout_asset
from compliance.models import CustodyReceipt, CustodySigningSession, CustodyTemplate
from compliance.services import close_pending_custody_receipt, flag_custody_receipt
from core.models import ObjectChange
from core.tests.mixins import TenantTestMixin, grant
from extras.models import JournalEntry, JournalEntryKindChoices
from licenses.models import License, LicenseSeatAssignment, Software
from organization.models import AssetHolder, Location, Role, Site, Tenant
from organization.services.offboarding import build_offboarding_export_data
from organization.services.offboarding_actions import (
    bulk_checkin_holder_assets,
    bulk_close_or_flag_holder_custody_receipts,
    bulk_reclaim_holder_seats,
)
from organization.views import offboarding_views
from organization.views.offboarding_views import _form_error_message, _validation_message
from subscriptions.models import (
    BillingCycleChoices,
    Subscription,
    SubscriptionAssignment,
    SubscriptionStatusChoices,
    SubscriptionTypeChoices,
)
from subscriptions.services import reclaim_subscription_assignment

User = get_user_model()

ALL_OFFBOARDING_PERMS = {
    "organization.view_assetholder",
    "assets.change_asset",
    "licenses.delete_licenseseatassignment",
    "subscriptions.delete_subscriptionassignment",
    "compliance.view_custodyreceipt",
    "compliance.change_custodyreceipt",
    "extras.add_journalentry",
}


class OffboardingWorkflowTestBase(TenantTestMixin, TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Offboard Tenant", slug="offboard-tenant")
        self.other_tenant = Tenant.objects.create(name="Other Tenant", slug="other-tenant")
        self.manufacturer = Manufacturer.objects.create(name="Offboard Mfg", slug="offboard-mfg")
        self.site = Site.objects.create(name="Offboard Site", slug="offboard-site", tenant=self.tenant)
        self.location = Location.objects.create(
            name="Offboard Location",
            slug="offboard-location",
            site=self.site,
            tenant=self.tenant,
        )
        self.status = StatusLabel.objects.create(
            name="Offboard Available", slug="offboard-available", type="deployable"
        )
        self.deployed = StatusLabel.objects.create(name="Offboard Deployed", slug="offboard-deployed", type="deployed")
        self.asset = Asset.objects.create(
            name="Offboard Laptop",
            asset_tag="OFF-001",
            status=self.status,
            tenant=self.tenant,
        )
        self.asset2 = Asset.objects.create(
            name="Offboard Phone",
            asset_tag="OFF-002",
            status=self.status,
            tenant=self.tenant,
        )
        self.holder = AssetHolder.objects.create(
            first_name="Ada",
            last_name="Lovelace",
            upn="ada@offboard.example.com",
            email="ada@offboard.example.com",
            tenant=self.tenant,
        )
        self.other_holder = AssetHolder.objects.create(
            first_name="Grace",
            last_name="Hopper",
            upn="grace@offboard.example.com",
            email="grace@offboard.example.com",
            tenant=self.tenant,
        )
        self.foreign_holder = AssetHolder.objects.create(
            first_name="Foreign",
            last_name="Holder",
            upn="foreign@other.example.com",
            email="foreign@other.example.com",
            tenant=self.other_tenant,
        )
        self.foreign_asset = Asset.objects.create(
            name="Foreign Laptop",
            asset_tag="FOREIGN-001",
            status=self.status,
            tenant=self.other_tenant,
        )
        self.operator = self._make_member("offboard-operator", ALL_OFFBOARDING_PERMS)
        self.client_login_to_tenant(self.operator, self.tenant)

    def _make_member(self, username, permissions):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="offboard-test-password",
        )
        role = Role.objects.create(
            tenant=self.tenant,
            name=f"{username}-role",
            permissions=sorted(permissions),
        )
        grant(user, self.tenant, role)
        return user

    def _login_permissions(self, username, permissions):
        user = self._make_member(username, permissions)
        self.client_login_to_tenant(user, self.tenant)
        return user

    def _checkout(self, asset, holder=None):
        holder = holder or self.holder
        with self.tenant_context(self.tenant):
            checkout_asset(asset, holder=holder, status=self.deployed)
        return AssetAssignment.objects.get(asset=asset, is_active=True)

    def _make_license_seat(self, holder=None):
        holder = holder or self.holder
        software, _created = Software.objects.get_or_create(
            name="Offboard Software",
            tenant=self.tenant,
            defaults={"manufacturer": self.manufacturer},
        )
        license_row = License.objects.create(
            name="Offboard License",
            software=software,
            seats=10,
            tenant=self.tenant,
        )
        return LicenseSeatAssignment.objects.create(license=license_row, assigned_holder=holder)

    def _make_subscription_assignment(self, holder=None):
        holder = holder or self.holder
        supplier_row = Supplier.objects.create(name="Offboard Supplier", slug="offboard-supplier")
        subscription = Subscription.objects.create(
            name="Offboard Subscription",
            supplier=supplier_row,
            tenant=self.tenant,
            type=SubscriptionTypeChoices.SAAS,
            status=SubscriptionStatusChoices.ACTIVE,
            renewal_cost=49.99,
            currency="EUR",
            billing_cycle=BillingCycleChoices.ANNUAL,
            licensed_quantity=5,
        )
        holder_ct = ContentType.objects.get_for_model(AssetHolder)
        return SubscriptionAssignment.objects.create(
            subscription=subscription,
            content_type=holder_ct,
            object_id=holder.pk,
        )

    def _make_custody_receipt(self, asset=None, holder=None, assignment=None):
        asset = asset or self.asset
        holder = holder or self.holder
        category = Category.objects.create(
            name=f"Offboard Cat {asset.pk} {timezone.now().timestamp()}",
            slug=f"offboard-cat-{asset.pk}-{CustodyReceipt.objects.count()}",
        )
        template = CustodyTemplate.objects.create(
            tenant=self.tenant,
            category=category,
            is_active=True,
            require_acceptance=True,
            signature_provider="local",
            name="Offboard EULA",
            eula_text="Offboard EULA terms.",
            disclaimer="Sign here.",
        )
        return CustodyReceipt.objects.create(
            asset=asset,
            holder=holder,
            assignment=assignment,
            custody_template=template,
            eula_text="Offboard custody terms.",
        )

    def _post(self, url_name, holder, data, **extra):
        url = reverse(f"organization:{url_name}", kwargs={"pk": holder.pk})
        return self.client.post(url, data, **extra)


class BulkCheckinTests(OffboardingWorkflowTestBase):
    def test_bulk_checkin_updates_assignment_and_audits(self):
        assignment = self._checkout(self.asset)
        url = reverse("organization:assetholder_offboarding_checkin_assets", kwargs={"pk": self.holder.pk})
        response = self.client.post(
            url,
            {
                "assignment_ids": [assignment.pk],
                "status": self.status.pk,
                "location": self.location.pk,
                "notes": "Returned at desk",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("tab=offboarding", response["Location"])
        assignment.refresh_from_db()
        self.assertFalse(assignment.is_active)
        self.assertIsNotNone(assignment.checked_in_at)
        self.assertEqual(assignment.checked_in_by_id, self.operator.pk)
        self.assertIn("Returned at desk", assignment.notes)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.status_id, self.status.pk)
        self.assertEqual(self.asset.location_id, self.location.pk)
        assignment_ct = ContentType.objects.get_for_model(AssetAssignment)
        self.assertTrue(
            ObjectChange._base_manager.filter(
                changed_object_type=assignment_ct,
                changed_object_id=assignment.pk,
                action="update",
            ).exists()
        )

    def test_bulk_checkin_supersedes_pending_custody_receipt_and_cancels_session(self):
        assignment = self._checkout(self.asset)
        receipt = self._make_custody_receipt(asset=self.asset, holder=self.holder, assignment=assignment)
        session = CustodySigningSession.objects.create(
            receipt=receipt,
            operator=self.operator,
            intended_holder=self.holder,
        )
        url = reverse("organization:assetholder_offboarding_checkin_assets", kwargs={"pk": self.holder.pk})
        response = self.client.post(url, {"assignment_ids": [assignment.pk]})
        self.assertEqual(response.status_code, 302)
        receipt.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(receipt.acceptance_status, CustodyReceipt.STATUS_SUPERSEDED)
        self.assertIsNotNone(session.canceled_at)

    def test_bulk_checkin_htmx_returns_204_with_triggers(self):
        assignment = self._checkout(self.asset)
        url = reverse("organization:assetholder_offboarding_checkin_assets", kwargs={"pk": self.holder.pk})
        response = self.client.post(
            url,
            {"assignment_ids": [assignment.pk]},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 204)
        triggers = json.loads(response["HX-Trigger"])
        self.assertIn("closeModalEvent", triggers)
        self.assertIn("showMessage", triggers)
        self.assertIn("tableRefreshRequired", triggers)

    def test_bulk_checkin_rejects_cross_holder_ids_without_partial_write(self):
        own = self._checkout(self.asset, self.holder)
        other = self._checkout(self.asset2, self.other_holder)
        with self.tenant_context(self.tenant):
            with self.assertRaises(ValidationError):
                bulk_checkin_holder_assets(
                    self.holder,
                    [own.pk, other.pk],
                    actor=self.operator,
                )
        own.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(own.is_active)
        self.assertTrue(other.is_active)

    def test_bulk_checkin_rejects_malformed_selections(self):
        cases = [
            (None, "No items were selected."),
            ([], "No items were selected."),
            ([""], "No items were selected."),
            ([None], "No items were selected."),
            (["not-an-int"], "Invalid selection in asset assignments."),
            ([-5], "Invalid selection in asset assignments."),
        ]
        for raw_ids, expected in cases:
            with self.subTest(raw_ids=raw_ids):
                with self.tenant_context(self.tenant):
                    with self.assertRaises(ValidationError) as caught:
                        bulk_checkin_holder_assets(self.holder, raw_ids, actor=self.operator)
                self.assertIn(expected, str(caught.exception))

    def test_bulk_checkin_accepts_scalar_assignment_id(self):
        assignment = self._checkout(self.asset)
        with self.tenant_context(self.tenant):
            result = bulk_checkin_holder_assets(self.holder, str(assignment.pk), actor=self.operator)
        self.assertEqual(result["checked_in"], 1)
        assignment.refresh_from_db()
        self.assertFalse(assignment.is_active)


class ReclaimSeatsTests(OffboardingWorkflowTestBase):
    def test_reclaim_license_and_subscription_with_audit(self):
        seat = self._make_license_seat()
        subscription_assignment = self._make_subscription_assignment()
        url = reverse("organization:assetholder_offboarding_reclaim_seats", kwargs={"pk": self.holder.pk})
        response = self.client.post(
            url,
            {
                "license_seat_ids": [seat.pk],
                "subscription_assignment_ids": [subscription_assignment.pk],
                "reason": "Departing",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(LicenseSeatAssignment.all_objects.get(pk=seat.pk).deleted_at)
        self.assertIsNotNone(SubscriptionAssignment.all_objects.get(pk=subscription_assignment.pk).deleted_at)
        sub_ct = ContentType.objects.get_for_model(Subscription)
        self.assertTrue(
            ObjectChange._base_manager.filter(
                changed_object_type=sub_ct,
                changed_object_id=subscription_assignment.subscription_id,
                action="update",
            ).exists()
        )
        seat_ct = ContentType.objects.get_for_model(LicenseSeatAssignment)
        self.assertTrue(
            ObjectChange._base_manager.filter(
                changed_object_type=seat_ct,
                changed_object_id=seat.pk,
                action="delete",
            ).exists()
        )

    def test_reclaim_rejects_cross_holder_seat_without_partial_write(self):
        own = self._make_license_seat(self.holder)
        other = self._make_license_seat(self.other_holder)
        with self.tenant_context(self.tenant):
            with self.assertRaises(ValidationError):
                bulk_reclaim_holder_seats(
                    self.holder,
                    license_seat_ids=[own.pk, other.pk],
                    actor=self.operator,
                )
        self.assertIsNone(LicenseSeatAssignment.all_objects.get(pk=own.pk).deleted_at)
        self.assertIsNone(LicenseSeatAssignment.all_objects.get(pk=other.pk).deleted_at)

    def test_reclaim_requires_license_or_subscription_selection(self):
        with self.tenant_context(self.tenant):
            with self.assertRaises(ValidationError):
                bulk_reclaim_holder_seats(
                    self.holder,
                    license_seat_ids=(),
                    subscription_assignment_ids=(),
                    actor=self.operator,
                )

    def test_reclaim_subscription_includes_reason_in_audit_message(self):
        subscription_assignment = self._make_subscription_assignment()
        with self.tenant_context(self.tenant), patch.object(Subscription, "_log_change") as log_change:
            result = reclaim_subscription_assignment(
                subscription_assignment,
                user=self.operator,
                reason="Offboarding",
            )
        self.assertIn("Reason: Offboarding", result["message"])
        log_change.assert_called_once()
        self.assertIn("Reason: Offboarding", log_change.call_args.kwargs["message"])
        self.assertIsNotNone(SubscriptionAssignment.all_objects.get(pk=subscription_assignment.pk).deleted_at)


class CustodyActionTests(OffboardingWorkflowTestBase):
    def test_close_receipt_supersedes_and_cancels_signing_session(self):
        receipt = self._make_custody_receipt()
        session = CustodySigningSession.objects.create(
            receipt=receipt,
            operator=self.operator,
            intended_holder=self.holder,
        )
        url = reverse("organization:assetholder_offboarding_custody", kwargs={"pk": self.holder.pk})
        response = self.client.post(
            url,
            {"receipt_ids": [receipt.pk], "action": "close", "reason": "No longer needed"},
        )
        self.assertEqual(response.status_code, 302)
        receipt.refresh_from_db()
        session.refresh_from_db()
        self.assertEqual(receipt.acceptance_status, CustodyReceipt.STATUS_SUPERSEDED)
        self.assertIsNotNone(session.canceled_at)
        receipt_ct = ContentType.objects.get_for_model(CustodyReceipt)
        self.assertTrue(
            ObjectChange._base_manager.filter(
                changed_object_type=receipt_ct,
                changed_object_id=receipt.pk,
                action="update",
            ).exists()
        )

    def test_flag_receipt_keeps_pending_and_creates_journal_entry(self):
        receipt = self._make_custody_receipt()
        url = reverse("organization:assetholder_offboarding_custody", kwargs={"pk": self.holder.pk})
        response = self.client.post(
            url,
            {"receipt_ids": [receipt.pk], "action": "flag", "note": "Missing signature"},
        )
        self.assertEqual(response.status_code, 302)
        receipt.refresh_from_db()
        self.assertEqual(receipt.acceptance_status, CustodyReceipt.STATUS_PENDING)
        entry = JournalEntry.objects.filter(
            model=ContentType.objects.get_for_model(CustodyReceipt),
            object_id=receipt.pk,
        ).latest("created")
        self.assertIn("Missing signature", entry.comment)

    def test_close_refuses_accepted_or_declined_receipt(self):
        for status in (CustodyReceipt.STATUS_ACCEPTED, CustodyReceipt.STATUS_DECLINED):
            receipt = self._make_custody_receipt()
            receipt.acceptance_status = status
            receipt.save(update_fields=["acceptance_status"])
            with self.tenant_context(self.tenant):
                with self.assertRaises(ValidationError):
                    close_pending_custody_receipt(receipt, actor=self.operator, reason="x")
                with self.assertRaises(ValidationError):
                    flag_custody_receipt(receipt, actor=self.operator, note="x")
            receipt.refresh_from_db()
            self.assertEqual(receipt.acceptance_status, status)

    def test_close_pending_receipt_records_reason_and_supports_system_actor(self):
        receipt = self._make_custody_receipt()
        with self.tenant_context(self.tenant):
            closed = close_pending_custody_receipt(receipt, actor=self.operator, reason="Departed")
        self.assertEqual(closed.acceptance_status, CustodyReceipt.STATUS_SUPERSEDED)
        receipt.refresh_from_db()
        self.assertEqual(receipt.acceptance_status, CustodyReceipt.STATUS_SUPERSEDED)

        system_receipt = self._make_custody_receipt(asset=self.asset2)
        with self.tenant_context(self.tenant):
            closed_by_system = close_pending_custody_receipt(system_receipt, reason="")
        self.assertEqual(closed_by_system.acceptance_status, CustodyReceipt.STATUS_SUPERSEDED)

    def test_close_and_flag_reject_receipt_outside_actor_scope(self):
        foreign_receipt = self._make_custody_receipt(asset=self.foreign_asset, holder=self.foreign_holder)
        with self.tenant_context(self.tenant):
            with self.assertRaises(ValidationError):
                close_pending_custody_receipt(foreign_receipt, actor=self.operator, reason="Departed")
            with self.assertRaises(ValidationError):
                flag_custody_receipt(foreign_receipt, actor=self.operator, note="Needs review")
        foreign_receipt.refresh_from_db()
        self.assertEqual(foreign_receipt.acceptance_status, CustodyReceipt.STATUS_PENDING)

    def test_flag_receipt_requires_non_blank_note(self):
        receipt = self._make_custody_receipt()
        with self.tenant_context(self.tenant):
            for note in ("", "   "):
                with self.subTest(note=note):
                    with self.assertRaises(ValidationError):
                        flag_custody_receipt(receipt, actor=self.operator, note=note)
        receipt.refresh_from_db()
        self.assertEqual(receipt.acceptance_status, CustodyReceipt.STATUS_PENDING)

    def test_bulk_custody_rejects_invalid_action(self):
        receipt = self._make_custody_receipt()
        with self.tenant_context(self.tenant):
            with self.assertRaises(ValidationError):
                bulk_close_or_flag_holder_custody_receipts(
                    self.holder,
                    [receipt.pk],
                    action="invalid",
                    actor=self.operator,
                )

    def test_journal_entry_kind_classifies_flag_info_and_override(self):
        receipt = self._make_custody_receipt()
        flagged = JournalEntry.objects.create(
            content_object=receipt,
            user=self.operator,
            comment="Custody receipt flagged: Missing signature",
        )
        self.assertEqual(flagged.kind, JournalEntryKindChoices.WARNING)
        self.assertEqual(flagged.get_kind_display(), str(JournalEntryKindChoices.WARNING.label))

        info = JournalEntry.objects.create(content_object=receipt, user=self.operator, comment="Routine note")
        self.assertEqual(info.kind, JournalEntryKindChoices.INFO)
        self.assertEqual(info.get_kind_display(), str(JournalEntryKindChoices.INFO.label))

        info._kind_override = JournalEntryKindChoices.WARNING
        self.assertEqual(info.kind, JournalEntryKindChoices.WARNING)
        self.assertEqual(info.get_kind_display(), str(JournalEntryKindChoices.WARNING.label))


class OffboardingActionErrorHandlingTests(OffboardingWorkflowTestBase):
    def test_anonymous_post_redirects_to_login(self):
        self.client.logout()
        url = reverse("organization:assetholder_offboarding_checkin_assets", kwargs={"pk": self.holder.pk})
        response = self.client.post(url, {})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_invalid_form_htmx_and_standard_returns_error(self):
        custody_url = reverse("organization:assetholder_offboarding_custody", kwargs={"pk": self.holder.pk})
        data = {"action": "flag", "reason": "", "note": ""}

        htmx = self.client.post(custody_url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(htmx.status_code, 204)
        htmx_payload = json.loads(htmx["HX-Trigger"])
        self.assertEqual(htmx_payload["showMessage"]["level"], "danger")
        self.assertIn("A reason or note is required.", htmx_payload["showMessage"]["message"])

        standard = self.client.post(custody_url, data)
        self.assertEqual(standard.status_code, 302)
        self.assertIn("tab=offboarding", standard["Location"])

    def test_service_validation_error_htmx_and_standard_returns_error(self):
        checkin_url = reverse(
            "organization:assetholder_offboarding_checkin_assets",
            kwargs={"pk": self.holder.pk},
        )

        htmx = self.client.post(checkin_url, {}, HTTP_HX_REQUEST="true")
        self.assertEqual(htmx.status_code, 204)
        htmx_payload = json.loads(htmx["HX-Trigger"])
        self.assertEqual(htmx_payload["showMessage"]["level"], "danger")
        self.assertIn("No items were selected.", htmx_payload["showMessage"]["message"])

        standard = self.client.post(checkin_url, {})
        self.assertEqual(standard.status_code, 302)
        self.assertIn("tab=offboarding", standard["Location"])

    def test_error_message_helpers_fall_back_for_empty_errors_and_plain_exceptions(self):
        self.assertEqual(
            _form_error_message(offboarding_views.OffboardingCustodyActionForm()),
            "Please correct the form errors.",
        )
        self.assertEqual(_validation_message(RuntimeError("plain failure")), "plain failure")


class OffboardingBoundaryTests(OffboardingWorkflowTestBase):
    def test_cross_tenant_holder_returns_404_on_every_endpoint(self):
        with self.tenant_context(self.other_tenant):
            checkout_asset(self.foreign_asset, holder=self.foreign_holder, status=self.deployed)
        assignment = AssetAssignment.objects.get(asset=self.foreign_asset, is_active=True)
        endpoints = [
            ("post", "assetholder_offboarding_checkin_assets", {"assignment_ids": [assignment.pk]}),
            ("post", "assetholder_offboarding_reclaim_seats", {"license_seat_ids": [1]}),
            ("post", "assetholder_offboarding_custody", {"receipt_ids": [1], "action": "close", "reason": "x"}),
            ("get", "assetholder_offboarding_export_pdf", None),
            ("get", "assetholder_offboarding_export_csv", None),
        ]
        for method, name, data in endpoints:
            with self.subTest(endpoint=name):
                url = reverse(f"organization:{name}", kwargs={"pk": self.foreign_holder.pk})
                response = getattr(self.client, method)(url, data or {})
                self.assertEqual(response.status_code, 404)

    def test_missing_domain_permissions_return_403(self):
        assignment = self._checkout(self.asset)
        seat = self._make_license_seat()
        subscription_assignment = self._make_subscription_assignment()
        receipt = self._make_custody_receipt()
        checkin_url = reverse("organization:assetholder_offboarding_checkin_assets", kwargs={"pk": self.holder.pk})
        reclaim_url = reverse("organization:assetholder_offboarding_reclaim_seats", kwargs={"pk": self.holder.pk})
        custody_url = reverse("organization:assetholder_offboarding_custody", kwargs={"pk": self.holder.pk})

        self._login_permissions("viewer-only", {"organization.view_assetholder"})
        self.assertEqual(
            self.client.post(checkin_url, {"assignment_ids": [assignment.pk]}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reclaim_url, {"license_seat_ids": [seat.pk]}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reclaim_url, {"subscription_assignment_ids": [subscription_assignment.pk]}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(custody_url, {"receipt_ids": [receipt.pk], "action": "close", "reason": "x"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(custody_url, {"receipt_ids": [receipt.pk], "action": "flag", "note": "x"}).status_code,
            403,
        )
        self.assertTrue(AssetAssignment.objects.get(pk=assignment.pk).is_active)


class OffboardingExportsTests(OffboardingWorkflowTestBase):
    def test_export_data_contains_metadata_flags_and_recent_activity(self):
        assignment = self._checkout(self.asset)
        receipt = self._make_custody_receipt(assignment=assignment)
        with self.tenant_context(self.tenant):
            flag_custody_receipt(receipt, actor=self.operator, note="Check ID badge")
        with self.tenant_context(self.tenant):
            checkout_asset(self.asset2, holder=self.holder, status=self.deployed)
            second = AssetAssignment.objects.get(asset=self.asset2, is_active=True)
            bulk_checkin_holder_assets(self.holder, [second.pk], actor=self.operator)
        with self.tenant_context(self.tenant):
            data = build_offboarding_export_data(
                self.holder,
                actor=self.operator,
                include_custody=True,
                request_id="req-offboard",
            )
        self.assertTrue(data.header["readiness"].startswith("INCOMPLETE"))
        self.assertEqual(data.header["request_id"], "req-offboard")
        self.assertEqual(len(data.digest), 64)
        custody_groups = [group for group in data.obligations if group["kind"] == "custody_receipt"]
        self.assertTrue(custody_groups)
        self.assertIn("Check ID badge", custody_groups[0]["items"][0]["description"])
        self.assertTrue(data.recent_activity)
        self.assertEqual(data.recent_activity[0]["asset_tag"], self.asset2.asset_tag)
        restricted = build_offboarding_export_data(
            self.holder,
            actor=self.operator,
            include_custody=False,
        )
        self.assertIn("Custody receipts omitted (insufficient permission)", restricted.omissions)
        self.assertFalse(restricted.obligations_by_class.get("custody_receipt"))

    def test_pdf_export_headers_and_content(self):
        self._checkout(self.asset)
        url = reverse("organization:assetholder_offboarding_export_pdf", kwargs={"pk": self.holder.pk})
        with patch(
            "organization.views.offboarding_views.report_pdf_bytes",
            return_value=b"%PDF-test",
        ) as render_pdf:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn(f"offboarding-{self.holder.pk}-", response["Content-Disposition"])
        self.assertTrue(response["Content-Disposition"].endswith('.pdf"'))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        rendered_html = render_pdf.call_args.args[0]
        self.assertIn("HR / Compliance Sign-off", rendered_html)
        self.assertIn("Ada Lovelace", rendered_html)
        self.assertIn("INCOMPLETE", rendered_html)

    def test_csv_export_redacts_custody_and_neutralizes_formulas(self):
        self.holder.first_name = "=2+2"
        self.holder.save(update_fields=["first_name"])
        self._make_custody_receipt()
        self._login_permissions("csv-viewer", {"organization.view_assetholder"})
        url = reverse("organization:assetholder_offboarding_export_csv", kwargs={"pk": self.holder.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertTrue(response["Content-Disposition"].endswith('.csv"'))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        content = response.content.decode("utf-8")
        self.assertIn("Custody receipts omitted (insufficient permission)", content)
        self.assertIn("'=2+2 Lovelace", content)
        rows = list(csv.reader(io.StringIO(content)))
        self.assertTrue(any("'=2+2 Lovelace" in cell for row in rows for cell in row))

    def test_csv_endpoint_requires_view_holder_permission(self):
        self._login_permissions("no-holder-view", set())
        url = reverse("organization:assetholder_offboarding_export_csv", kwargs={"pk": self.holder.pk})
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_pdf_export_render_failure_returns_500(self):
        self._checkout(self.asset)
        url = reverse("organization:assetholder_offboarding_export_pdf", kwargs={"pk": self.holder.pk})
        with patch(
            "organization.views.offboarding_views.report_pdf_bytes",
            side_effect=RuntimeError("render failed"),
        ):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 500)
        self.assertIn("Unable to render", response.content.decode())

    def test_csv_export_renders_obligations_recent_activity_and_empty_sections(self):
        self._checkout(self.asset)
        self._checkout(self.asset2)
        with self.tenant_context(self.tenant):
            second = AssetAssignment.objects.get(asset=self.asset2, is_active=True)
            bulk_checkin_holder_assets(self.holder, [second.pk], actor=self.operator, notes="Returned at desk")

        url = reverse("organization:assetholder_offboarding_export_csv", kwargs={"pk": self.holder.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        rows = list(csv.reader(io.StringIO(content)))
        self.assertTrue(any("Assigned asset" in cell for row in rows for cell in row))
        self.assertTrue(any(self.asset2.asset_tag in cell for row in rows for cell in row))
        self.assertIn("Returned at desk", content)

        empty_url = reverse("organization:assetholder_offboarding_export_csv", kwargs={"pk": self.other_holder.pk})
        empty_response = self.client.get(empty_url)
        self.assertEqual(empty_response.status_code, 200)
        empty_content = empty_response.content.decode("utf-8")
        self.assertIn("No outstanding obligations.", empty_content)
        self.assertIn("No recent offboarding activity.", empty_content)

    def test_offboarding_tab_export_links_disable_htmx_boost(self):
        detail_url = reverse("organization:assetholder_detail", kwargs={"pk": self.holder.pk})
        response = self.client.get(f"{detail_url}?tab=offboarding")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        pdf_url = reverse("organization:assetholder_offboarding_export_pdf", kwargs={"pk": self.holder.pk})
        csv_url = reverse("organization:assetholder_offboarding_export_csv", kwargs={"pk": self.holder.pk})
        self.assertRegex(html, rf'href="{pdf_url}"[^>]*hx-boost="false"')
        self.assertRegex(html, rf'href="{csv_url}"[^>]*hx-boost="false"')
