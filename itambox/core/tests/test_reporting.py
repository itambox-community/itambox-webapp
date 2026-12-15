from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone, translation
from django_q.models import Schedule

from core.reports.contracts import ReportPermissionDenied
from core.tasks.utils import TaskResult, TaskStatus
from extras.models import (
    NotificationChannel,
    ReportGenerationArchive,
    ReportTemplate,
    ScheduledReport,
    ScheduledReportScopeAuthorization,
)
from extras.tasks.reports import (
    _archive_report_output,
    _deliver_report_channels,
    _deliver_report_email,
    _DeliveryOutcome,
    _process_scheduled_report,
    _render_report_output,
    _ReportOutput,
    _resolve_authorized_scheduled_scope,
    _resolve_report_recipients,
    _resolve_report_scope,
    _run_now_invoker_denial,
    _run_scheduled_report_in_context,
)

User = get_user_model()


class ScheduledReportingAndAlertsTests(TestCase):
    def setUp(self):
        from organization.models import Tenant

        self.tenant = Tenant.objects.create(name="Report Tenant", slug="report-tenant")
        self.user = User.objects.create_user(username="reportuser", password="password123", is_superuser=True)
        # Create a report template
        self.template = ReportTemplate.objects.create(
            name="Asset Inventory Test Report",
            report_type=ReportTemplate.REPORT_TYPE_ASSET_SUMMARY,
            included_columns=["asset_tag", "name"],
            include_summary_cards=True,
        )

    def test_scheduled_report_validation_cron(self):
        """Test cron expression validation in ScheduledReport."""
        # 1. Valid cron
        report = ScheduledReport(
            name="Test Report 1", report=self.template, frequency="cron", cron_expression="0 8 * * 1-5"
        )
        report.full_clean()  # should not raise

        # 2. Invalid cron
        report_invalid = ScheduledReport(
            name="Test Report 2", report=self.template, frequency="cron", cron_expression="invalid_cron"
        )
        with self.assertRaises(ValidationError):
            report_invalid.full_clean()

    def test_scheduled_report_validation_recipients(self):
        """Test email recipients validation."""
        # Invalid email list
        report = ScheduledReport(
            name="Test Report 3", report=self.template, recipients="invalid_email, another_invalid"
        )
        with self.assertRaises(ValidationError):
            report.full_clean()

        # Valid email list
        report_valid = ScheduledReport(
            name="Test Report 4", report=self.template, recipients="test@example.com, user2@domain.co.uk"
        )
        report_valid.full_clean()

    def test_schedule_creation_in_view(self):
        """Test that Schedule is created or updated in ScheduledReport form_valid views."""
        self.client.force_login(self.user)
        url = reverse("extras:scheduledreport_create")
        data = {
            "name": "Active Weekly Report",
            "report": self.template.pk,
            "frequency": "weekly",
            "format": "html",
            "start_time": "09:30:00",
            "save_to_archive": True,
            "is_active": True,
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)

        # Retrieve created ScheduledReport
        sched = ScheduledReport.objects.get(name="Active Weekly Report")
        self.assertIsNotNone(sched.schedule)
        self.assertEqual(sched.schedule.schedule_type, Schedule.WEEKLY)
        self.assertEqual(sched.schedule.cron, "")

        # Verify next run is set and matches the configured time of day
        self.assertEqual(sched.schedule.next_run.time().hour, 9)
        self.assertEqual(sched.schedule.next_run.time().minute, 30)

    @patch("django.core.mail.EmailMessage")
    @patch("core.http.request_pinned")
    def test_generate_report_task_success(self, mock_request_pinned, mock_email_message):
        """Test general execution of report generation task, local archiving and dispatches."""
        # A tenant is required now — a tenantless report with no filter_tenants is refused
        # (WS5-6). The channel is scoped to the same tenant so it is visible under the run.
        from organization.models import Tenant

        tenant = Tenant.objects.create(name="Task Report Tenant", slug="report-tenant-gen")

        # Setup a Slack channel (report task dispatches to all enabled channels)
        channel_slack = NotificationChannel.objects.create(
            name="Test Slack Channel",
            channel_type=NotificationChannel.TYPE_SLACK,
            enabled=True,
            tenant=tenant,
            config={"webhook_url": "https://hooks.slack.com/services/test"},
        )

        # Create a scheduled report with the Slack channel and archiving active.
        sched = ScheduledReport.objects.create(
            name="Full Task Test Schedule",
            report=self.template,
            tenant=tenant,
            frequency="once",
            format="html",
            recipients="",
            save_to_archive=True,
        )
        sched.channels.add(channel_slack)

        # Mock the pinned-request response (used by Slack dispatch)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_request_pinned.return_value = mock_response

        # Execute task
        from extras.tasks.reports import generate_scheduled_report_task

        success = generate_scheduled_report_task(sched.pk)

        self.assertTrue(success)

        # Check archive entry was created
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "success")
        self.assertIsNotNone(sched.last_run)

        archive = ReportGenerationArchive.objects.filter(scheduled_report=sched).first()
        self.assertIsNotNone(archive)
        self.assertEqual(archive.status, "success")
        self.assertIsNotNone(archive.file)
        self.assertEqual(archive.file.mime_type, "text/html")

        # Verify Slack channel was called
        mock_request_pinned.assert_called_once()

    def test_compile_permission_error_is_a_generation_failure_without_archive_or_delivery(self):
        from extras.tasks.reports import generate_scheduled_report_task

        sched = ScheduledReport.objects.create(
            name="Unauthorized Compile Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            recipients="report-denial@example.test",
            save_to_archive=True,
        )

        with (
            patch("extras.tasks.reports.build_report_context", side_effect=PermissionError("scope denied")),
            patch("extras.tasks.reports._deliver_report_email") as deliver_email,
            patch("extras.tasks.reports._deliver_report_channels") as deliver_channels,
            patch("extras.tasks.reports._archive_report_output") as archive_output,
        ):
            result = generate_scheduled_report_task(sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.generation_failed")
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "terminal: report.generation_failed")
        self.assertEqual(ReportGenerationArchive.objects.filter(scheduled_report=sched).count(), 0)
        deliver_email.assert_not_called()
        deliver_channels.assert_not_called()
        archive_output.assert_not_called()

    def test_report_permission_denial_has_distinct_terminal_outcome_without_archive_or_delivery(self):
        from extras.tasks.reports import generate_scheduled_report_task

        sched = ScheduledReport.objects.create(
            name="Domain Permission Denial Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            recipients="report-denial@example.test",
            save_to_archive=True,
        )

        with (
            patch("extras.tasks.reports.build_report_context", side_effect=ReportPermissionDenied("denied")),
            patch("extras.tasks.reports._deliver_report_email") as deliver_email,
            patch("extras.tasks.reports._deliver_report_channels") as deliver_channels,
            patch("extras.tasks.reports._archive_report_output") as archive_output,
        ):
            result = generate_scheduled_report_task(sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.permission_denied")
        self.assertTrue(result.user_visible)
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "terminal: report.permission_denied")
        self.assertIsNone(sched.last_run_archive)
        self.assertEqual(ReportGenerationArchive.objects.filter(scheduled_report=sched).count(), 0)
        deliver_email.assert_not_called()
        deliver_channels.assert_not_called()
        archive_output.assert_not_called()

    def test_delivery_failure_is_partial_and_later_channels_are_attempted(self):
        """One channel failure is persisted without hiding later delivery success."""
        failed_channel = NotificationChannel.objects.create(
            name="Failing Report Channel",
            channel_type=NotificationChannel.TYPE_SLACK,
            enabled=True,
            tenant=self.tenant,
        )
        healthy_channel = NotificationChannel.objects.create(
            name="Healthy Report Channel",
            channel_type=NotificationChannel.TYPE_TEAMS,
            enabled=True,
            tenant=self.tenant,
        )
        sched = ScheduledReport.objects.create(
            name="Partial Delivery Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            save_to_archive=True,
        )
        sched.channels.add(failed_channel, healthy_channel)

        with patch("extras.tasks.reports.send_notification_to_channel", side_effect=[False, True]) as send_channel:
            from extras.tasks.reports import generate_scheduled_report_task

            self.assertTrue(generate_scheduled_report_task(sched.pk))

        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "partial")
        self.assertEqual(send_channel.call_count, 2)
        archive = ReportGenerationArchive.objects.get(scheduled_report=sched)
        self.assertEqual(archive.status, "success")
        # The compile/archive stage succeeded; the delivery stage carries its
        # own ledger instead of overloading the generation error field.
        self.assertEqual(archive.error_message, "")
        self.assertEqual(archive.delivery_status, "partial")
        self.assertEqual(sorted(target["status"] for target in archive.delivery_targets), ["failed", "ok"])
        failed_entry = next(target for target in archive.delivery_targets if target["status"] == "failed")
        self.assertEqual(failed_entry["error"], "channel.delivery_rejected")
        healthy_entry = next(target for target in archive.delivery_targets if target["status"] == "ok")
        self.assertEqual(healthy_entry["target"], f"channel:{healthy_channel.pk}")

    def test_delivery_outcome_marks_all_failures_as_failed(self):
        outcome = _DeliveryOutcome()
        outcome.record_failure("first")
        outcome.record_failure("second")

        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.attempted, 2)
        self.assertEqual(outcome.succeeded, 0)

    def test_delivery_outcome_tracks_success_and_partial(self):
        outcome = _DeliveryOutcome()
        # Attempting nothing at all is a recorded "none", never a silent success.
        self.assertEqual(outcome.status, "none")
        outcome.record_success()
        outcome.record_failure("one channel failed")
        self.assertEqual(outcome.status, "partial")
        self.assertEqual(outcome.attempted, 2)
        self.assertEqual(outcome.succeeded, 1)

        merged = _DeliveryOutcome()
        merged.merge(outcome)
        self.assertEqual(merged.status, "partial")
        self.assertEqual(merged.attempted, 2)

    def test_deliver_report_email_returns_false_without_recipients(self):
        sched = ScheduledReport.objects.create(
            name="No Recipient Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            save_to_archive=False,
        )
        self.assertEqual(_resolve_report_recipients(sched), [])
        self.assertFalse(_deliver_report_email(sched, self.template, _ReportOutput(email_body="body")))

    def test_deliver_report_channels_skips_disabled_channels(self):
        disabled_channel = NotificationChannel.objects.create(
            name="Disabled Report Channel",
            channel_type=NotificationChannel.TYPE_SLACK,
            enabled=False,
            tenant=self.tenant,
        )
        sched = ScheduledReport.objects.create(
            name="Disabled Channel Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
        )
        sched.channels.add(disabled_channel)
        with patch("extras.tasks.reports.send_notification_to_channel") as send_channel:
            outcome = _deliver_report_channels(sched, [], 0)
            send_channel.assert_not_called()
        # A disabled channel is never contacted; with no enabled targets the
        # delivery stage records "none" instead of a false success.
        self.assertEqual(outcome.status, "none")
        self.assertEqual(outcome.attempted, 0)
        self.assertEqual(outcome.targets, [])

    def test_report_preview_compilation_and_view(self):
        """Test report template context compilation and preview endpoint rendering without ValueError."""
        # Create some sample assets to exercise the asset summary report compilation path
        from assets.models import Asset, StatusLabel

        status, _ = StatusLabel.objects.get_or_create(name="Available", defaults={"type": StatusLabel.TYPE_DEPLOYABLE})

        Asset.objects.create(
            asset_tag="AST-1001",
            name="Developer Laptop",
            status=status,
            purchase_cost=1200.00,
            # Explicit currency so the per-currency summary card renders '$1,200.00';
            # without it the money filter falls back to ITAMBOX_DEFAULT_CURRENCY (EUR).
            currency="USD",
            tenant=self.tenant,
        )

        # Test direct compilation of context
        from core.tests.mixins import compile_report_with_system_authorization

        with translation.override("en"):
            headers, rows, summary_cards, grouped_data, chart_svg, context_data = (
                compile_report_with_system_authorization(self.template, active_tenant=self.tenant)
            )

        self.assertIn("Total Hardware Assets", [c["label"] for c in summary_cards])
        self.assertIn("$1,200.00", [c["value"] for c in summary_cards])

        # Test preview view POST endpoint
        self.client.force_login(self.user)
        url = reverse("extras:reporttemplate_preview")
        data = {
            "report_type": self.template.report_type,
            "name": self.template.name,
            "included_columns": self.template.included_columns,
            "include_summary_cards": "true",
            "include_distribution_chart": "true",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Asset Inventory Test Report", response.content)

    def test_once_schedule_uses_django_q_once_semantics(self):
        sched = ScheduledReport.objects.create(
            name="Once Schedule",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            is_active=True,
        )

        from extras.views import handle_report_scheduling

        handle_report_scheduling(sched)
        sched.refresh_from_db()
        self.assertIsNotNone(sched.schedule_id)
        self.assertEqual(sched.schedule.schedule_type, Schedule.ONCE)
        self.assertEqual(sched.schedule.repeats, -1)
        self.assertEqual(sched.schedule.cron, "")

    def test_scheduled_report_list_shows_active_designer_links(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("extras:scheduledreport_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("extras:reporttemplate_list"))

    @patch(
        "extras.views.reports.generate_scheduled_report_task",
        return_value=TaskResult(TaskStatus.TERMINAL, "report.delivery_failed", user_visible=True),
    )
    def test_trigger_reports_delivery_failure_after_successful_generation(self, mock_generate):
        sched = ScheduledReport.objects.create(
            name="Delivery Failure UI",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_HTML,
            save_to_archive=False,
        )
        sched.last_status = "failed"
        sched.save(update_fields=["last_status"])
        self.client.force_login(self.user)

        response = self.client.post(reverse("extras:scheduledreport_trigger", kwargs={"pk": sched.pk}))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(mock_generate.called)
        rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("all deliveries failed" in message for message in rendered_messages))

    def test_new_report_types_compilation(self):
        """Test that the new report types compile context and preview successfully."""
        from core.tests.mixins import compile_report_with_system_authorization

        # 1. Test asset_depreciation
        deprec_template = ReportTemplate.objects.create(
            name="Depreciation Report",
            report_type=ReportTemplate.REPORT_TYPE_ASSET_DEPRECIATION,
            included_columns=[
                "asset_tag",
                "name",
                "purchase_cost",
                "salvage_value",
                "depreciation_months",
                "current_value",
            ],
            include_summary_cards=True,
            include_distribution_chart=True,
        )
        headers, rows, summary_cards, grouped_data, chart_svg, context_data = compile_report_with_system_authorization(
            deprec_template, active_tenant=self.tenant
        )
        self.assertIn("Total Depreciable Assets", [c["label"] for c in summary_cards])
        self.assertIsNotNone(chart_svg)

        # 2. Test software_inventory
        software_template = ReportTemplate.objects.create(
            name="Software Report",
            report_type=ReportTemplate.REPORT_TYPE_SOFTWARE_INVENTORY,
            included_columns=[
                "software_name",
                "manufacturer",
                "version",
                "category",
                "license_type",
                "installed_count",
                "license_count",
            ],
            include_summary_cards=True,
            include_distribution_chart=True,
        )
        headers, rows, summary_cards, grouped_data, chart_svg, context_data = compile_report_with_system_authorization(
            software_template, active_tenant=self.tenant
        )
        self.assertIn("Total Software Products", [c["label"] for c in summary_cards])
        self.assertIsNotNone(chart_svg)

    @patch("extras.tasks.reports.build_report_context")
    def test_pre_archive_failure_preserves_status(self, mock_compile):
        """build_report_context raising before archive_entry is assigned must
        preserve the original failure — no UnboundLocalError."""
        from extras.tasks.reports import generate_scheduled_report_task
        from organization.models import Tenant

        tenant = Tenant.objects.create(name="Fail Tenant", slug="fail-tenant")
        sched = ScheduledReport.objects.create(
            name="Pre-Archive Failure Test",
            report=self.template,
            tenant=tenant,
            frequency="once",
            format="html",
            recipients="",
            save_to_archive=True,
        )
        mock_compile.side_effect = RuntimeError("SYNTHETIC: compiler failure")

        success = generate_scheduled_report_task(sched.pk)

        self.assertFalse(success)
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "terminal: report.generation_failed")
        self.assertEqual(ReportGenerationArchive.objects.filter(scheduled_report=sched).count(), 0)

    def test_report_output_helpers_cover_all_attachment_formats(self):
        template = SimpleNamespace(name="Helper Report")
        context_data = {"report": "context"}

        with patch("extras.tasks.reports._render_report_html", return_value="<html>report</html>"):
            html_output = _render_report_output(
                SimpleNamespace(format=ScheduledReport.FORMAT_HTML),
                template,
                [],
                [],
                context_data,
            )
        self.assertEqual(html_output.email_body, "<html>report</html>")

        with (
            patch("extras.tasks.reports._render_report_html", return_value="<html>pdf</html>"),
            patch("core.reports.exporters.report_pdf_bytes", return_value=b"pdf-bytes"),
        ):
            pdf_output = _render_report_output(
                SimpleNamespace(format=ScheduledReport.FORMAT_PDF), template, [], [], context_data
            )
        self.assertEqual(pdf_output.attachment_content, b"pdf-bytes")
        self.assertTrue(pdf_output.attachment_filename.endswith(".pdf"))

        with patch("core.reports.exporters.report_xlsx_bytes", return_value=b"xlsx-bytes"):
            xlsx_output = _render_report_output(
                SimpleNamespace(format=ScheduledReport.FORMAT_XLSX), template, ["Name"], [], context_data
            )
        self.assertEqual(xlsx_output.attachment_content, b"xlsx-bytes")
        self.assertTrue(xlsx_output.attachment_filename.endswith(".xlsx"))

        csv_output = _render_report_output(
            SimpleNamespace(format=ScheduledReport.FORMAT_CSV),
            template,
            ["Name"],
            [{"Name": "Asset, one"}],
            context_data,
        )
        self.assertIn('"Asset, one"', csv_output.attachment_content)
        self.assertTrue(csv_output.attachment_filename.endswith(".csv"))

        with self.assertRaises(ValueError):
            _render_report_output(SimpleNamespace(format="unknown"), template, [], [], context_data)

    def test_report_archive_and_email_helpers_cover_attachment_paths(self):
        sched = ScheduledReport.objects.create(
            name="CSV archive helper",
            report=self.template,
            tenant=self.tenant,
            frequency="once",
            format=ScheduledReport.FORMAT_CSV,
            save_to_archive=True,
        )
        output = _ReportOutput(
            email_body="CSV body",
            attachment_content="Name\nAsset\n",
            attachment_filename="helper.csv",
            attachment_mime="text/csv",
        )

        archive = _archive_report_output(sched, self.template, output, self.tenant)
        self.assertEqual(archive.status, "success")
        self.assertEqual(archive.file.mime_type, "text/csv")

        email_config = SimpleNamespace(enabled=True, from_address="from@example.com")
        with (
            patch("extras.tasks.reports.EmailSettings.load", return_value=email_config),
            patch("extras.tasks.reports.EmailMessage") as email_factory,
        ):
            sched.recipients = " recipient@example.com, "
            _deliver_report_email(sched, self.template, output)

        email = email_factory.return_value
        email.attach.assert_called_once_with("helper.csv", "Name\nAsset\n", "text/csv")
        email.send.assert_called_once_with(fail_silently=False)

        sched.format = ScheduledReport.FORMAT_HTML
        html_output = _ReportOutput(email_body="<html>body</html>")
        with (
            patch("extras.tasks.reports.EmailSettings.load", return_value=email_config),
            patch("extras.tasks.reports.EmailMessage") as email_factory,
        ):
            _deliver_report_email(sched, self.template, html_output)
        self.assertEqual(email_factory.return_value.content_subtype, "html")

        with patch("extras.tasks.reports.EmailSettings.load", return_value=None):
            with self.assertRaises(ValidationError):
                _deliver_report_email(sched, self.template, html_output)

    def test_report_scope_refuses_unscoped_schedules(self):
        empty_relation = MagicMock()
        empty_relation.all.return_value = []
        sched = SimpleNamespace(
            tenant=None,
            report=SimpleNamespace(tenant=None, filter_tenants=empty_relation),
            filter_tenants=empty_relation,
            name="Unscoped helper",
        )

        self.assertIsNone(_resolve_report_scope(sched))

    def test_channel_delivery_reports_partial_failures_and_skips_disabled_channels(self):
        channels = [
            SimpleNamespace(pk=1, name="email", enabled=True),
            SimpleNamespace(pk=2, name="disabled", enabled=False),
            SimpleNamespace(pk=3, name="webhook", enabled=True),
            SimpleNamespace(pk=4, name="slack", enabled=True),
        ]
        sched = SimpleNamespace(
            name="Channel report",
            format=ScheduledReport.FORMAT_HTML,
            channels=SimpleNamespace(all=lambda: channels),
        )
        with patch(
            "extras.tasks.reports.send_notification_to_channel",
            side_effect=[True, RuntimeError("webhook down"), False],
        ):
            outcome = _deliver_report_channels(sched, [{"label": "Rows", "value": "2"}], 2)

        self.assertEqual(outcome.attempted, 3)
        self.assertEqual(outcome.succeeded, 1)
        self.assertEqual(outcome.status, "partial")
        self.assertEqual(outcome.failures, ["channel.delivery_failed", "channel.delivery_rejected"])
        # The per-target ledger carries channel identity, so a retry can
        # re-attempt exactly the failed channels.
        self.assertEqual(
            [(target["target"], target["status"], target["error"]) for target in outcome.targets],
            [
                ("channel:1", "ok", ""),
                ("channel:3", "failed", "channel.delivery_failed"),
                ("channel:4", "failed", "channel.delivery_rejected"),
            ],
        )

    def test_scheduled_delivery_email_exception_is_observable(self):
        sched = ScheduledReport.objects.create(
            name="Email failure",
            report=self.template,
            tenant=self.tenant,
            format=ScheduledReport.FORMAT_HTML,
            recipients="a@example.com",
            save_to_archive=True,
            is_active=True,
        )
        archive = ReportGenerationArchive.objects.create(
            scheduled_report=sched,
            format=ScheduledReport.FORMAT_HTML,
            status="running",
            tenant=self.tenant,
        )
        run_started_at = timezone.now()
        ScheduledReport.objects.filter(pk=sched.pk).update(last_run=run_started_at)
        output = _ReportOutput(email_body="body")
        with (
            patch("extras.tasks.reports.build_report_context", return_value=([], [], [], {}, "", {})),
            patch("extras.tasks.reports._render_report_output", return_value=output),
            patch("extras.tasks.reports._archive_report_output", return_value=archive),
            patch("extras.tasks.reports._resolve_report_recipients", return_value=["a@example.com"]),
            patch("extras.tasks.reports._deliver_report_email", side_effect=RuntimeError("smtp down")),
            patch("extras.tasks.reports._deliver_report_channels", return_value=_DeliveryOutcome()),
        ):
            success = _process_scheduled_report(sched, self.tenant, [], run_started_at=run_started_at)

        self.assertFalse(success)
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "failed")
        self.assertEqual(sched.last_run_archive_id, archive.pk)
        archive.refresh_from_db()
        self.assertEqual(archive.delivery_status, "failed")
        self.assertEqual(
            archive.delivery_targets,
            [
                {
                    "target": "email",
                    "label": "email",
                    "status": "failed",
                    "error": "email.delivery_failed",
                    "retried": False,
                    "details": {
                        "recipients": ["a@example.com"],
                        "payload": {"subject": "[Scheduled Report] Email failure", "body": "body"},
                    },
                }
            ],
        )

    def test_scheduled_delivery_false_email_is_observable(self):
        sched = ScheduledReport.objects.create(
            name="False email delivery",
            report=self.template,
            tenant=self.tenant,
            format=ScheduledReport.FORMAT_HTML,
            recipients="a@example.com",
            save_to_archive=False,
            is_active=True,
        )
        run_started_at = timezone.now()
        ScheduledReport.objects.filter(pk=sched.pk).update(last_run=run_started_at)
        output = _ReportOutput(email_body="body")
        with (
            patch("extras.tasks.reports.build_report_context", return_value=([], [], [], {}, "", {})),
            patch("extras.tasks.reports._render_report_output", return_value=output),
            patch("extras.tasks.reports._archive_report_output", return_value=None),
            patch("extras.tasks.reports._resolve_report_recipients", return_value=["a@example.com"]),
            patch("extras.tasks.reports._deliver_report_email", return_value=False),
            patch("extras.tasks.reports._deliver_report_channels", return_value=_DeliveryOutcome()),
        ):
            success = _process_scheduled_report(sched, self.tenant, [], run_started_at=run_started_at)

        self.assertFalse(success)
        sched.refresh_from_db()
        self.assertEqual(sched.last_status, "failed")
        self.assertIsNone(sched.last_run_archive_id)


class ScheduledReportScopeAuthorizationTests(TestCase):
    def setUp(self):
        from organization.models import Tenant

        self.tenant_a = Tenant.objects.create(name="Schedule Tenant A", slug="schedule-tenant-a")
        self.tenant_b = Tenant.objects.create(name="Schedule Tenant B", slug="schedule-tenant-b")
        self.tenant_c = Tenant.objects.create(name="Schedule Tenant C", slug="schedule-tenant-c")
        self.user = User.objects.create_superuser(username="schedule-authorizer", password="password123")
        self.template = ReportTemplate.objects.create(
            name="Cross-Tenant Schedule Template",
            report_type=ReportTemplate.REPORT_TYPE_ASSET_SUMMARY,
            tenant=self.tenant_a,
        )
        self.sched = ScheduledReport.objects.create(
            name="Cross-Tenant Schedule",
            report=self.template,
            tenant=self.tenant_a,
            format=ScheduledReport.FORMAT_HTML,
            save_to_archive=False,
            is_active=True,
        )
        self.sched.filter_tenants.add(self.tenant_a, self.tenant_b)

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_unauthorized_broad_schedule_is_rejected_before_generation(self, mock_process):
        from core.tasks.utils import TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.scope_unauthorized")
        mock_process.assert_not_called()
        self.sched.refresh_from_db()
        self.assertIsNone(self.sched.last_run)

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_scope_tenants_all_soft_deleted_fails_closed(self, mock_process):
        from core.tasks.utils import TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        deleted_scope = ScheduledReport.objects.create(
            name="Deleted-Scope Schedule",
            report=self.template,
            tenant=self.tenant_a,
            format=ScheduledReport.FORMAT_HTML,
            save_to_archive=False,
            is_active=True,
        )
        deleted_scope.filter_tenants.add(self.tenant_b)
        ScheduledReportScopeAuthorization.approve(deleted_scope, self.user)
        self.tenant_b.delete()

        result = generate_scheduled_report_task(deleted_scope.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.scope_missing")
        mock_process.assert_not_called()
        deleted_scope.refresh_from_db()
        self.assertIsNone(deleted_scope.last_run)

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_principal_lacking_one_persisted_tenant_is_rejected(self, mock_process):
        from core.tasks.utils import TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task
        from organization.models import Membership, Role, RoleGrant, RoleGrantScope

        limited_user = User.objects.create_user(username="limited-scope-authorizer", password="password123")
        role = Role.objects.create(
            tenant=self.tenant_a,
            name="Tenant A Report Viewer",
            permissions=["reports.view_cross_tenant_reports"],
        )
        membership = Membership.objects.create(user=limited_user, tenant=self.tenant_a)
        grant = RoleGrant.objects.create(membership=membership, role=role)
        RoleGrantScope.objects.create(role_grant=grant, scope_type=RoleGrantScope.SCOPE_OWN)
        ScheduledReportScopeAuthorization.approve(self.sched, limited_user)
        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.scope_unauthorized")
        mock_process.assert_not_called()
        self.sched.refresh_from_db()
        self.assertIsNone(self.sched.last_run)

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_authorized_broad_schedule_runs_as_approved_principal_and_exact_scope(self, mock_process):
        from core.context import get_current_all_accessible, get_current_tenant, get_current_user
        from core.tasks.utils import TaskResult, TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task
        from organization.models import Membership, Role, RoleGrant, RoleGrantScope

        authorized_user = User.objects.create_user(username="non-superuser-authorizer", password="password123")
        for tenant in (self.tenant_a, self.tenant_b):
            role = Role.objects.create(
                tenant=tenant,
                name=f"Report Viewer {tenant.pk}",
                permissions=["reports.view_cross_tenant_reports"],
            )
            membership = Membership.objects.create(user=authorized_user, tenant=tenant)
            grant = RoleGrant.objects.create(membership=membership, role=role)
            RoleGrantScope.objects.create(role_grant=grant, scope_type=RoleGrantScope.SCOPE_OWN)

        self.assertEqual(
            list(self.sched.filter_tenants.values_list("pk", flat=True)),
            [self.tenant_a.pk, self.tenant_b.pk],
        )
        self.assertTrue(self.sched.scope_requires_authorization())
        authorization = ScheduledReportScopeAuthorization.objects.create(
            scheduled_report=self.sched,
            authorized_by=authorized_user,
            scope_tenant_ids=[self.tenant_a.pk, self.tenant_b.pk],
        )
        self.assertEqual(authorization.scope_tenant_ids, [self.tenant_a.pk, self.tenant_b.pk])

        def process(sched, active_tenant, filter_tenants, run_started_at=None):
            self.assertEqual(get_current_user().pk, authorized_user.pk)
            self.assertIsNone(get_current_tenant())
            self.assertTrue(get_current_all_accessible())
            self.assertEqual([tenant.pk for tenant in filter_tenants], [self.tenant_a.pk, self.tenant_b.pk])
            return TaskResult(TaskStatus.SUCCESS, "report.completed")

        mock_process.side_effect = process
        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.SUCCESS)
        mock_process.assert_called_once()

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_scope_change_after_approval_fails_closed_without_cross_tenant_expansion(self, mock_process):
        from core.tasks.utils import TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        self.sched.filter_tenants.add(self.tenant_c)

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.scope_unauthorized")
        mock_process.assert_not_called()

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_ordinary_single_tenant_schedule_does_not_require_approval(self, mock_process):
        from core.context import get_current_all_accessible, get_current_tenant
        from core.tasks.utils import TaskResult, TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        self.sched.filter_tenants.clear()

        def process(sched, active_tenant, filter_tenants, run_started_at=None):
            self.assertEqual(get_current_tenant().pk, self.tenant_a.pk)
            self.assertFalse(get_current_all_accessible())
            self.assertEqual(filter_tenants, [])
            return TaskResult(TaskStatus.SUCCESS, "report.completed")

        mock_process.side_effect = process

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.SUCCESS)
        mock_process.assert_called_once()

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_revoked_approval_fails_closed_at_generation(self, mock_process):
        from core.tasks.utils import TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        authorization = ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        approved_at = authorization.approved_at
        ScheduledReportScopeAuthorization.revoke(self.sched, self.user)
        authorization.refresh_from_db()
        # Revocation must not stamp over the original approval time.
        self.assertEqual(authorization.approved_at, approved_at)

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.scope_unauthorized")
        mock_process.assert_not_called()
        self.sched.refresh_from_db()
        self.assertIsNone(self.sched.last_run)

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_revoked_schedule_wound_back_to_single_tenant_runs_normally(self, mock_process):
        from core.context import get_current_tenant
        from core.tasks.utils import TaskResult, TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        ScheduledReportScopeAuthorization.revoke(self.sched, self.user)
        self.sched.filter_tenants.clear()

        def process(sched, active_tenant, filter_tenants, run_started_at=None):
            self.assertEqual(get_current_tenant().pk, self.tenant_a.pk)
            self.assertEqual(filter_tenants, [])
            return TaskResult(TaskStatus.SUCCESS, "report.completed")

        mock_process.side_effect = process

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.SUCCESS)
        mock_process.assert_called_once()

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_schedule_wound_back_with_a_live_approval_runs_single_tenant(self, mock_process):
        from core.context import get_current_all_accessible, get_current_tenant
        from core.tasks.utils import TaskResult, TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        self.sched.filter_tenants.clear()

        def process(sched, active_tenant, filter_tenants, run_started_at=None):
            self.assertEqual(get_current_tenant().pk, self.tenant_a.pk)
            self.assertFalse(get_current_all_accessible())
            self.assertEqual(filter_tenants, [])
            return TaskResult(TaskStatus.SUCCESS, "report.completed")

        mock_process.side_effect = process

        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.SUCCESS)
        mock_process.assert_called_once()

    @patch("extras.tasks.reports._process_scheduled_report")
    def test_approve_after_revoke_restores_generation(self, mock_process):
        from core.tasks.utils import TaskResult, TaskStatus
        from extras.tasks.reports import generate_scheduled_report_task

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        ScheduledReportScopeAuthorization.revoke(self.sched, self.user)
        authorization = ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        self.assertFalse(authorization.is_revoked())
        self.assertIsNone(authorization.revoked_at)
        self.assertIsNone(authorization.revoked_by)

        mock_process.return_value = TaskResult(TaskStatus.SUCCESS, "report.completed")
        result = generate_scheduled_report_task(self.sched.pk)

        self.assertEqual(result.status, TaskStatus.SUCCESS)
        mock_process.assert_called_once()

    def test_revoke_requires_the_cross_tenant_permission(self):
        from django.core.exceptions import PermissionDenied

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        limited = User.objects.create_user(username="revoke-limited", password="password123")
        with self.assertRaises(PermissionDenied):
            ScheduledReportScopeAuthorization.revoke(self.sched, limited)

    def test_revoke_requires_reach_over_the_stored_scope(self):
        from django.core.exceptions import PermissionDenied

        from organization.models import Membership, Role, RoleGrant, RoleGrantScope

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        partial = User.objects.create_user(username="revoke-partial", password="password123")
        role = Role.objects.create(
            tenant=self.tenant_a, name="CT A only", permissions=["reports.view_cross_tenant_reports"]
        )
        membership = Membership.objects.create(user=partial, tenant=self.tenant_a)
        grant_ = RoleGrant.objects.create(membership=membership, role=role)
        RoleGrantScope.objects.create(role_grant=grant_, scope_type=RoleGrantScope.SCOPE_OWN)
        with self.assertRaises(PermissionDenied):
            ScheduledReportScopeAuthorization.revoke(self.sched, partial)
        authorization = ScheduledReportScopeAuthorization.objects.get(scheduled_report=self.sched)
        self.assertFalse(authorization.is_revoked())

    def test_revoke_requires_an_existing_approval(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            ScheduledReportScopeAuthorization.revoke(self.sched, self.user)

    def test_revoke_of_a_revoked_approval_is_rejected(self):
        from django.core.exceptions import ValidationError

        ScheduledReportScopeAuthorization.approve(self.sched, self.user)
        ScheduledReportScopeAuthorization.revoke(self.sched, self.user)
        with self.assertRaises(ValidationError):
            ScheduledReportScopeAuthorization.revoke(self.sched, self.user)


class ReportCrossTenantPermissionTests(TestCase):
    """RBAC matrix from WP-9a: permission gate for cross-tenant report aggregation."""

    def setUp(self):
        from itambox.middleware import set_current_user
        from organization.models import Membership, Role, RoleGrant, RoleGrantScope, Tenant

        self.tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a")
        self.tenant_b = Tenant.objects.create(name="Tenant B", slug="tenant-b")
        self.user = User.objects.create_user(username="reportuser", password="pass")
        # User is a member of tenant A with a role that does NOT include the
        # cross-tenant reports permission.
        role = Role.objects.create(tenant=self.tenant_a, name="Basic", permissions=["extras.view_reporttemplate"])
        membership = Membership.objects.create(user=self.user, tenant=self.tenant_a)
        self.membership = membership
        grant = RoleGrant.objects.create(membership=membership, role=role)
        RoleGrantScope.objects.create(role_grant=grant, scope_type=RoleGrantScope.SCOPE_OWN)
        set_current_user(self.user)
        self.template = ReportTemplate.objects.create(
            name="Asset Inventory",
            report_type=ReportTemplate.REPORT_TYPE_ASSET_SUMMARY,
            included_columns=["asset_tag", "name"],
        )

    def test_no_active_tenant_without_permission_raises_permission_denied(self):
        """Non-holder + empty filter_tenants + no active_tenant → PermissionDenied."""
        from core.reports import build_report_context

        with self.assertRaises(PermissionError):
            build_report_context(self.template, active_tenant=None, filter_tenants=None)

    def test_non_holder_with_active_tenant_falls_back_to_single_tenant(self):
        """Non-holder + empty filter_tenants + active_tenant → single-tenant."""
        from core.reports.orchestration import _resolve_report_scope

        self.assertEqual(_resolve_report_scope(self.tenant_a, None), [self.tenant_a])

    def test_holder_with_empty_filter_tenants_gets_global_aggregation(self):
        """Holder + empty filter_tenants + active_tenant → global aggregation."""
        from organization.models import Role, RoleGrant, RoleGrantScope

        # Grant the cross-tenant permission.
        holder_role = Role.objects.create(
            tenant=self.tenant_a,
            name="Global Viewer",
            permissions=["extras.view_reporttemplate", "reports.view_cross_tenant_reports"],
        )
        holder_grant = RoleGrant.objects.create(membership=self.membership, role=holder_role)
        RoleGrantScope.objects.create(role_grant=holder_grant, scope_type=RoleGrantScope.SCOPE_OWN)
        # Flush the per-backend permission cache on the user so the new grant is visible.
        if hasattr(self.user, "_perm_cache"):
            del self.user._perm_cache

        from core.reports.orchestration import _resolve_report_scope

        self.assertIsNone(
            _resolve_report_scope(self.tenant_a, None),
            "holder should keep filter_tenants=None for global aggregation",
        )


class ScheduledReportWorkerGuardTests(TestCase):
    """Fail-closed principal and scope guards in the scheduled-report worker."""

    def test_context_entry_failure_denies_the_run(self):
        sched = SimpleNamespace(pk=17)
        task_context = MagicMock()
        task_context.return_value.__enter__.side_effect = PermissionDenied("scope refused")
        with patch("extras.tasks.reports.TaskContext", task_context):
            result = _run_scheduled_report_in_context(
                sched,
                SimpleNamespace(id=5, pk=5),
                None,
                scope_authorized_user_id=None,
                invoked_by_user_id=41,
                scope_requires_authorization=False,
            )
        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.permission_denied")

    def test_system_authorization_issuance_failure_continues_to_processing(self):
        sched = SimpleNamespace(pk=17, report=SimpleNamespace(report_type="asset_summary"))
        ctx = MagicMock()
        ctx.user = None
        ctx.log_context = {}
        ctx.authorize_system.side_effect = RuntimeError("issuance failed")
        task_context = MagicMock()
        task_context.return_value.__enter__.return_value = ctx
        processed = TaskResult(TaskStatus.TERMINAL, "report.scope_missing", user_visible=True)
        provider = MagicMock()
        provider.required_permissions.return_value = ("assets.view_asset",)
        with (
            patch("extras.tasks.reports.TaskContext", task_context),
            patch("extras.tasks.reports.get_report_provider", return_value=provider),
            patch("extras.tasks.reports._process_scheduled_report", return_value=processed),
        ):
            result = _run_scheduled_report_in_context(
                sched,
                None,
                None,
                scope_authorized_user_id=None,
                invoked_by_user_id=None,
                scope_requires_authorization=False,
            )
        self.assertIs(result, processed)

    def test_broad_run_binds_the_invoking_user_over_the_stored_approver(self):
        sched = SimpleNamespace(pk=17)
        task_context = MagicMock()
        task_context.return_value.__enter__.return_value = MagicMock()
        processed = TaskResult(TaskStatus.SUCCESS, "report.completed")
        with (
            patch("extras.tasks.reports.TaskContext", task_context),
            patch("extras.tasks.reports._process_scheduled_report", return_value=processed),
        ):
            result = _run_scheduled_report_in_context(
                sched,
                None,
                [SimpleNamespace(id=1, pk=1)],
                scope_authorized_user_id=41,
                invoked_by_user_id=42,
                scope_requires_authorization=True,
            )
        self.assertIs(result, processed)
        self.assertEqual(task_context.call_args.kwargs["user_id"], 42)

    def test_unattended_broad_run_keeps_the_stored_approver(self):
        sched = SimpleNamespace(pk=17)
        task_context = MagicMock()
        task_context.return_value.__enter__.return_value = MagicMock()
        processed = TaskResult(TaskStatus.SUCCESS, "report.completed")
        with (
            patch("extras.tasks.reports.TaskContext", task_context),
            patch("extras.tasks.reports._process_scheduled_report", return_value=processed),
        ):
            result = _run_scheduled_report_in_context(
                sched,
                None,
                [SimpleNamespace(id=1, pk=1)],
                scope_authorized_user_id=41,
                invoked_by_user_id=None,
                scope_requires_authorization=True,
            )
        self.assertIs(result, processed)
        self.assertEqual(task_context.call_args.kwargs["user_id"], 41)

    def test_actorless_single_tenant_run_binds_no_user(self):
        sched = SimpleNamespace(pk=17, report=SimpleNamespace(report_type="asset_summary"))
        ctx = MagicMock()
        ctx.user = None
        task_context = MagicMock()
        task_context.return_value.__enter__.return_value = ctx
        processed = TaskResult(TaskStatus.SUCCESS, "report.completed")
        provider = MagicMock()
        provider.required_permissions.return_value = ("assets.view_asset",)
        with (
            patch("extras.tasks.reports.TaskContext", task_context),
            patch("extras.tasks.reports.get_report_provider", return_value=provider),
            patch("extras.tasks.reports._process_scheduled_report", return_value=processed),
        ):
            result = _run_scheduled_report_in_context(
                sched,
                SimpleNamespace(id=5, pk=5),
                None,
                scope_authorized_user_id=None,
                invoked_by_user_id=None,
                scope_requires_authorization=False,
            )
        self.assertIs(result, processed)
        self.assertIsNone(task_context.call_args.kwargs["user_id"])

    def test_run_now_invoker_denial_paths(self):
        sched = SimpleNamespace(pk=17)
        with patch("extras.tasks.reports.get_user_model") as user_model:
            user_model.return_value._base_manager.filter.side_effect = RuntimeError("lookup failed")
            result = _run_now_invoker_denial(sched, 41)
        self.assertEqual(result.status, TaskStatus.TERMINAL)
        self.assertEqual(result.code, "report.permission_denied")

        with patch("extras.tasks.reports.get_user_model") as user_model:
            user_model.return_value._base_manager.filter.return_value.first.return_value = None
            result = _run_now_invoker_denial(sched, 41)
        self.assertEqual(result.code, "report.permission_denied")

        with patch("extras.tasks.reports.get_user_model") as user_model:
            user_model.return_value._base_manager.filter.return_value.first.return_value = SimpleNamespace(
                is_active=False
            )
            result = _run_now_invoker_denial(sched, 41)
        self.assertEqual(result.code, "report.permission_denied")

        with patch("extras.tasks.reports.get_user_model") as user_model:
            user_model.return_value._base_manager.filter.return_value.first.return_value = SimpleNamespace(
                is_active=True
            )
            self.assertIsNone(_run_now_invoker_denial(sched, 41))

    def test_scope_resolution_returning_none_yields_scope_missing(self):
        with patch("extras.tasks.reports._resolve_report_scope", return_value=None):
            result = _resolve_authorized_scheduled_scope(SimpleNamespace(pk=17))
        self.assertIsInstance(result, TaskResult)
        self.assertEqual(result.code, "report.scope_missing")
