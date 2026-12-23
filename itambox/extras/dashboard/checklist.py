"""First-run setup checklist for newly installed ITAMbox instances.

The checklist is shown to superusers on the dashboard until they complete the
core setup steps (or dismiss it). It is built here, away from the view, so the
step predicates and progress calculation can be unit-tested directly.
"""

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from assets.models import Asset, Category, StatusLabel
from core.managers import Scope
from organization.models import Location, Tenant
from users.models import UserPreference

FIRST_RUN_CHECKLIST_DISMISSED_KEY = "first_run_checklist_dismissed"
REQUIRED_STEP_COUNT = 3


def is_first_run_checklist_dismissed(user):
    """Return whether ``user`` has dismissed the first-run checklist."""
    if not getattr(user, "is_authenticated", False):
        return False
    data = UserPreference.objects.filter(user=user).values_list("data", flat=True).first()
    if not isinstance(data, dict):
        return False
    return bool(data.get(FIRST_RUN_CHECKLIST_DISMISSED_KEY, False))


def _catalog_exists(model):
    """Return whether ``model`` has an active row in the current scope.

    Status labels and categories are global reference data without a tenant
    column, so their soft-delete managers have no ``for_scope`` method; they are
    visible in every active scope when any row exists. Use ``for_scope`` when a
    model's manager provides it (mirroring the dashboard widget scoping helper).
    """
    qs = model.objects.all()
    if hasattr(qs, "for_scope"):
        qs = qs.for_scope(Scope.current())
    return qs.exists()


def build_first_run_checklist(user):
    """Build the first-run checklist context for ``DashboardView``.

    Returns a dict with ``show`` plus the step list and required-step progress.
    Non-superusers and dismissed users get ``show=False`` without running the
    step queries.
    """
    context = {
        "show": False,
        "steps": [],
        "required_total": REQUIRED_STEP_COUNT,
        "required_completed": 0,
    }

    if not getattr(user, "is_superuser", False):
        return context
    if is_first_run_checklist_dismissed(user):
        return context

    scope = Scope.current()
    has_tenant = Tenant.objects.exists()
    has_catalog = _catalog_exists(StatusLabel) and _catalog_exists(Category)
    has_location = Location.objects.for_scope(scope).exists()
    has_assets = Asset.objects.for_scope(scope).exists()

    steps = [
        {
            "key": "tenant",
            "title": _("Create your first tenant"),
            "description": _("Tenants separate your IT data and access boundaries."),
            "completed": has_tenant,
            "optional": False,
            "action_links": [
                {
                    "label": _("Create tenant"),
                    "url": reverse("organization:tenant_create"),
                },
            ],
        },
        {
            "key": "catalog",
            "title": _("Review base status labels & categories"),
            "description": _("Confirm the default catalogue entries fit your organization."),
            "completed": has_catalog,
            "optional": False,
            "action_links": [
                {
                    "label": _("Status labels"),
                    "url": reverse("assets:statuslabel_list"),
                },
                {
                    "label": _("Categories"),
                    "url": reverse("assets:category_list"),
                },
            ],
        },
        {
            "key": "location",
            "title": _("Add your first location"),
            "description": _("Locations track where assets are deployed or stored."),
            "completed": has_location,
            "optional": False,
            "action_links": [
                {
                    "label": _("Add location"),
                    "url": reverse("organization:location_create"),
                },
            ],
        },
        {
            "key": "assets",
            "title": _("Import existing assets (optional: CSV or Snipe-IT)"),
            "description": _("Bring in an existing asset inventory from a CSV file or Snipe-IT."),
            "completed": has_assets,
            "optional": True,
            "action_links": [
                {
                    "label": _("Import CSV"),
                    "url": reverse("generic_import", kwargs={"app_label": "assets", "model_name": "asset"}),
                },
                {
                    "label": _("Snipe-IT guide"),
                    "url": "/static/docs/integration/migrate-from-snipe-it.html",
                },
            ],
        },
    ]

    required_completed = sum(1 for step in steps if not step["optional"] and step["completed"])
    all_completed = all(step["completed"] for step in steps)

    return {
        "show": not all_completed,
        "steps": steps,
        "required_total": REQUIRED_STEP_COUNT,
        "required_completed": required_completed,
    }
