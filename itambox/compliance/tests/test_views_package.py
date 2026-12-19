"""Import surface of the compliance views package (#1204)."""

import importlib

from django.test import SimpleTestCase

from compliance import views
from compliance.views import constants, custody_receipts, custody_signing, custody_templates, signature_provider_configs

OWNERS = {
    "CUSTODY_LINK_TTL": constants,
    "CUSTODY_TOKEN_PATTERN": constants,
    "CustodyReceiptPrepareView": custody_receipts,
    "CustodyReceiptPdfExportView": custody_receipts,
    "_custody_receipt_pdf_context": custody_receipts,
    "custody_eula_sign": custody_signing,
    "custody_provider_return": custody_signing,
    "signature_provider_callback": custody_signing,
    "_receipt_period_is_active": custody_signing,
    "CustodyTemplateListView": custody_templates,
    "custody_template_preview": custody_templates,
    "SignatureProviderConfigEditView": signature_provider_configs,
}


class ComplianceViewsPackageTests(SimpleTestCase):
    def test_package_reexports_are_the_owning_module_objects(self):
        for name, owner in OWNERS.items():
            with self.subTest(name=name):
                self.assertIs(getattr(views, name), getattr(owner, name))

    def test_every_exported_name_resolves(self):
        for name in views.__all__:
            with self.subTest(name=name):
                self.assertTrue(hasattr(views, name))

    def test_urlconf_imports_cleanly(self):
        urls = importlib.import_module("compliance.urls")
        self.assertTrue(urls.urlpatterns)
