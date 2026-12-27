from django.utils.translation import gettext_lazy as _

from core.choice_sets import ChoiceSet


class ObjectChangeActionChoices(ChoiceSet):
    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_DELETE = "delete"
    ACTION_CHECKOUT = "checkout"
    ACTION_CHECKIN = "checkin"
    ACTION_AUDIT = "audit"

    CHOICES = (
        (ACTION_CREATE, _("Created"), "success"),
        (ACTION_UPDATE, _("Updated"), "info"),
        (ACTION_DELETE, _("Deleted"), "danger"),
        (ACTION_CHECKOUT, _("Checked Out"), "warning"),
        (ACTION_CHECKIN, _("Checked In"), "primary"),
        (ACTION_AUDIT, _("Audited"), "purple"),
    )


class EventActionChoices(ChoiceSet):
    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_DELETE = "delete"
    ACTION_RESTORE = "restore"
    ACTION_CHECKOUT = "checkout"
    ACTION_CHECKIN = "checkin"

    CHOICES = (
        (ACTION_CREATE, _("Create"), "success"),
        (ACTION_UPDATE, _("Update"), "info"),
        (ACTION_DELETE, _("Delete"), "danger"),
        # Emitted on a soft-delete restore (set -> None), and on the asset
        # checkout/checkin flows: the six-value V1 event vocabulary published
        # for the webhook envelope's ``event`` field.
        (ACTION_RESTORE, _("Restore"), "success"),
        (ACTION_CHECKOUT, _("Checkout"), "warning"),
        (ACTION_CHECKIN, _("Checkin"), "primary"),
    )


class JobStatusChoices(ChoiceSet):
    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    CHOICES = (
        (STATUS_PENDING, _("Pending"), "secondary"),
        (STATUS_RUNNING, _("Running"), "warning"),
        (STATUS_COMPLETED, _("Completed"), "success"),
        (STATUS_FAILED, _("Failed"), "danger"),
    )


# Persisted but internal to the platform: no REST, GraphQL, SCIM or webhook
# surface exposes these values in 1.x, so they are deliberately absent from the
# published enum contract (recorded in UNINVENTORIED_INTERNAL_ENUMS in
# scripts/contract_policy.py, mirroring core.JobStatusChoices).
class IntegrationConfigType(ChoiceSet):
    OIDC = "oidc"
    SAML = "saml"
    LDAP = "ldap"
    INTUNE = "intune"
    LOGIN_DISCOVERY = "login_discovery"
    REQUISITION_AUTO_APPROVAL = "requisition_auto_approval"

    CHOICES = (
        (OIDC, _("OIDC"), "info"),
        (SAML, _("SAML"), "info"),
        (LDAP, _("LDAP"), "info"),
        (INTUNE, _("Intune"), "info"),
        (LOGIN_DISCOVERY, _("Login Discovery"), "secondary"),
        (REQUISITION_AUTO_APPROVAL, _("Requisition Auto-Approval"), "secondary"),
    )


class IntegrationTestStatus(ChoiceSet):
    UNTESTED = "untested"
    PASSED = "passed"
    FAILED = "failed"

    CHOICES = (
        (UNTESTED, _("Untested"), "secondary"),
        (PASSED, _("Passed"), "success"),
        (FAILED, _("Failed"), "danger"),
    )
