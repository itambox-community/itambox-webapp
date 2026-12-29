from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Prefetch
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.exceptions import ValidationError as DRFValidationError

from itambox.api.permissions import StrictTenantPermission, TokenPermissions
from itambox.api.viewsets import ITAMBoxModelViewSet
from licenses.filters import LicenseFilterSet, LicenseSeatAssignmentFilterSet
from licenses.models import License, LicenseSeatAssignment
from licenses.services import checkin_license_seat
from software.models import InstalledSoftware

from .serializers import LicenseSeatAssignmentSerializer, LicenseSerializer


class LicenseViewSet(ITAMBoxModelViewSet):
    permission_classes = [TokenPermissions, StrictTenantPermission]
    queryset = License.objects.with_counts().select_related("software__manufacturer").prefetch_related("tags").all()
    serializer_class = LicenseSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = LicenseFilterSet


class LicenseSeatAssignmentViewSet(ITAMBoxModelViewSet):
    permission_classes = [TokenPermissions, StrictTenantPermission]
    # The nested license branch is a SerializerMethodField, so the serializer-driven
    # auto-prefetch in ITAMBoxModelViewSet cannot see it. These Prefetch objects load
    # the whole graph the nested LicenseSerializer walks — including the with_counts()
    # annotation behind License.available_seats — in a constant number of queries.
    # Declared on the class queryset, they are processed before the auto-prefetch
    # appends its plain lookups and win the dedup without a duplicate-lookup error.
    queryset = (
        LicenseSeatAssignment.objects.select_related("asset", "assigned_holder")
        .prefetch_related(
            Prefetch(
                "license",
                queryset=License.objects.with_counts()
                .select_related("software__manufacturer", "software__tenant", "tenant", "subscription", "cost_center")
                .prefetch_related("tags", "software__tags"),
            ),
            Prefetch(
                "installed_software",
                queryset=InstalledSoftware.objects.select_related("software", "asset"),
            ),
        )
        .all()
    )
    serializer_class = LicenseSeatAssignmentSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = LicenseSeatAssignmentFilterSet

    def perform_destroy(self, instance):
        # Route through checkin_license_seat() so the parent-License changelog entry
        # ("Checked in seat from …") is recorded on the API DELETE path, matching the
        # UI path.  The service soft-deletes the assignment and emits _log_change().
        try:
            checkin_license_seat(assignment=instance)
        except DjangoValidationError as exc:
            raise DRFValidationError(exc.messages) from exc
