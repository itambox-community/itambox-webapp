from django.test import SimpleTestCase

import assets.services as services
from assets.services import (
    _disposal_guards,
    assignments,
    checkin_asset,
    checkout_asset,
    checkout_kit,
    disposals,
    dispose_asset,
    kits,
    repairs,
)


class SpecificationServiceNamespaceTests(SimpleTestCase):
    def test_public_services_are_the_objects_of_their_owning_modules(self):
        self.assertIs(checkout_asset, assignments.checkout_asset)
        self.assertIs(checkin_asset, assignments.checkin_asset)
        self.assertIs(services.active_assignment_of, assignments.active_assignment_of)
        self.assertIs(dispose_asset, disposals.dispose_asset)
        self.assertIs(services.update_asset_disposal, disposals.update_asset_disposal)
        self.assertIs(services.cancel_asset_disposal, disposals.cancel_asset_disposal)
        self.assertIs(services.disposal_service_payload, disposals.disposal_service_payload)
        self.assertIs(services.DISPOSAL_METADATA_FIELDS, disposals.DISPOSAL_METADATA_FIELDS)
        self.assertIs(checkout_kit, kits.checkout_kit)
        for name in (
            "issue_repair_loaner",
            "complete_repair",
            "active_repair_loan",
            "repair_holder",
            "REPAIR_ACTION_CHOICES",
            "REPAIR_ACTION_NONE",
            "REPAIR_ACTION_RETURN",
            "REPAIR_ACTION_REPLACE",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(services, name), getattr(repairs, name))
        self.assertIs(services._active_disposal_error, _disposal_guards._active_disposal_error)
        self.assertIs(services._assert_no_active_disposal, _disposal_guards._assert_no_active_disposal)

    def test_owning_modules_and_dependency_direction(self):
        self.assertEqual(checkout_asset.__module__, "assets.services.assignments")
        self.assertEqual(dispose_asset.__module__, "assets.services.disposals")
        self.assertEqual(checkout_kit.__module__, "assets.services.kits")
        self.assertIs(disposals.checkin_asset, assignments.checkin_asset)
        self.assertIs(repairs.dispose_asset, disposals.dispose_asset)
        self.assertIs(kits.checkout_asset, assignments.checkout_asset)

    def test_logger_and_mail_seam_resolve_from_the_package(self):
        self.assertIs(services.logger, assignments.logger)
        self.assertEqual(services.logger.name, "assets.services.assignments")
        self.assertIs(services.send_mail, assignments.send_mail)
        self.assertTrue(callable(services.send_mail))
