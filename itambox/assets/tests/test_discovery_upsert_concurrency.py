"""Serial concurrency regressions for discovery upserts (#1260).

The live path must lock the matched Asset row first, then its children in the
same order as the asset archive aggregate. These PostgreSQL two-connection
tests pin the three races called out in review: two external_id-only sources on
one asset, an external_id+serial match racing a serial-only match, and an
upsert racing an asset archive.
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import OperationalError, close_old_connections, connection, connections, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from assets import archive_services
from assets.models import Asset, AssetDiscoveryLink, StatusLabel
from assets.services import discovery_upsert as service
from assets.services.discovery_upsert import upsert_discovered_assets
from core.managers import set_current_membership, set_current_tenant
from core.tests.mixins import grant
from itambox.middleware import _current_user, _request_id
from organization.models import Role, Tenant
from users.models import Token

User = get_user_model()

pytestmark = [pytest.mark.serial_only, pytest.mark.django_db(transaction=True)]

PERMISSIONS = [
    "assets.add_asset",
    "assets.change_asset",
    "assets.add_manufacturer",
    "assets.add_assettype",
    "software.add_software",
    "software.add_installedsoftware",
    "software.change_installedsoftware",
    "software.delete_installedsoftware",
]


@pytest.fixture
def discovery_env(db):
    tenant = Tenant.objects.create(name="Discovery Race Tenant", slug=f"discovery-race-{uuid4().hex[:6]}")
    actor = User.objects.create_user(username=f"discovery-race-{uuid4().hex[:6]}", password="password")
    role = Role.objects.create(tenant=tenant, name="Discovery Race Role", permissions=PERMISSIONS)
    grant(actor, tenant, role)
    status = StatusLabel.objects.create(
        name="Race Available",
        slug=f"race-available-{uuid4().hex[:6]}",
        type="deployable",
        color="28a745",
    )
    return tenant, actor, status


def _set_connection_context(tenant, actor):
    set_current_tenant(tenant)
    set_current_membership(None)
    request_token = _request_id.set(uuid4())
    user_token = _current_user.set(actor)
    return request_token, user_token


def _clear_connection_context(request_token, user_token):
    _request_id.reset(request_token)
    _current_user.reset(user_token)
    set_current_tenant(None)
    set_current_membership(None)


def _set_application_name(name: str):
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT set_config('application_name', %s, false)", [name])


def _upsert_worker(tenant_id, actor_id, source, items, results, errors, application_name):
    close_old_connections()
    try:
        _set_application_name(application_name)
        tenant = Tenant._base_manager.get(pk=tenant_id)
        actor = User._base_manager.get(pk=actor_id)
        request_token, user_token = _set_connection_context(tenant, actor)
        try:
            results.append(upsert_discovered_assets(tenant, actor, source, items))
        finally:
            _clear_connection_context(request_token, user_token)
    except Exception as exc:  # report thread failures in the test thread
        errors.append(exc)
    finally:
        connections["default"].close()


def _archive_worker(tenant_id, actor_id, asset_id, results, errors, application_name):
    close_old_connections()
    try:
        _set_application_name(application_name)
        tenant = Tenant._base_manager.get(pk=tenant_id)
        actor = User._base_manager.get(pk=actor_id)
        request_token, user_token = _set_connection_context(tenant, actor)
        try:
            asset = Asset.all_objects.get(pk=asset_id)
            results.append(archive_services.archive_asset(asset, actor=actor))
        finally:
            _clear_connection_context(request_token, user_token)
    except Exception as exc:
        errors.append(exc)
    finally:
        connections["default"].close()


def _wait_until_blocked(application_name: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE application_name = %s AND state = 'active'",
                [application_name],
            )
            row = cursor.fetchone()
        if row and row[0] == "Lock":
            return True
        time.sleep(0.01)
    return False


def _join(thread, label):
    thread.join(timeout=20)
    assert not thread.is_alive(), f"{label} thread did not terminate"


def test_external_only_sources_on_one_asset_serialize_on_the_asset_lock(discovery_env):
    tenant, actor, status = discovery_env
    asset = Asset.objects.create(
        tenant=tenant,
        name="Initial Name",
        asset_tag=f"RACE-{uuid4().hex[:8]}",
        status=status,
    )
    link_a = AssetDiscoveryLink.objects.create(tenant=tenant, asset=asset, source="jamf", external_id="race-ext-a")
    link_b = AssetDiscoveryLink.objects.create(tenant=tenant, asset=asset, source="intune", external_id="race-ext-b")

    a_entered = threading.Event()
    release_a = threading.Event()
    b_applied = threading.Event()
    original_apply = service._apply_asset_updates

    def controlled_apply(plan, ctx):
        if plan.item.external_id == "race-ext-a":
            a_entered.set()
            assert release_a.wait(timeout=10), "source A was not released"
        else:
            b_applied.set()
        return original_apply(plan, ctx)

    results_a, errors_a = [], []
    results_b, errors_b = [], []
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(service, "_apply_asset_updates", controlled_apply)
        thread_a = threading.Thread(
            target=_upsert_worker,
            args=(
                tenant.pk,
                actor.pk,
                "jamf",
                [{"external_id": "race-ext-a", "name": "From A", "facts": {"marker": "a"}}],
                results_a,
                errors_a,
                "discovery-upsert-source-a",
            ),
        )
        thread_a.start()
        assert a_entered.wait(timeout=15), "source A never reached apply"
        thread_b = threading.Thread(
            target=_upsert_worker,
            args=(
                tenant.pk,
                actor.pk,
                "intune",
                [{"external_id": "race-ext-b", "name": "From B", "facts": {"marker": "b"}}],
                results_b,
                errors_b,
                "discovery-upsert-source-b",
            ),
        )
        thread_b.start()
        try:
            assert not b_applied.wait(timeout=0.5), "source B applied while source A held the asset lock"
        finally:
            release_a.set()
            _join(thread_a, "source A")
            _join(thread_b, "source B")

    assert not errors_a, errors_a
    assert not errors_b, errors_b
    assert results_a[0]["results"][0]["action"] == "update"
    assert results_b[0]["results"][0]["action"] == "update"
    asset.refresh_from_db()
    assert asset.name == "From B"
    link_a.refresh_from_db()
    link_b.refresh_from_db()
    assert link_a.facts["marker"] == "a"
    assert link_b.facts["marker"] == "b"


def test_external_and_serial_match_locks_the_asset_before_the_discovery_link(discovery_env):
    tenant, actor, status = discovery_env
    asset = Asset.objects.create(
        tenant=tenant,
        name="Lock Order",
        serial_number="LOCKORDER-RACE-SN",
        asset_tag=f"RACE-{uuid4().hex[:8]}",
        status=status,
    )
    link = AssetDiscoveryLink.objects.create(
        tenant=tenant, asset=asset, source="jamf", external_id="lockorder-race-ext"
    )

    holder_ready = threading.Event()
    release_holder = threading.Event()
    holder_errors = []

    def holder():
        close_old_connections()
        try:
            _set_application_name("discovery-lock-holder")
            with transaction.atomic():
                Asset.objects.select_for_update().get(pk=asset.pk)
                holder_ready.set()
                assert release_holder.wait(timeout=10), "lock holder was not released"
        except Exception as exc:
            holder_errors.append(exc)
            holder_ready.set()
        finally:
            connections["default"].close()

    upsert_results, upsert_errors = [], []
    holder_thread = threading.Thread(target=holder)
    upsert_thread = threading.Thread(
        target=_upsert_worker,
        args=(
            tenant.pk,
            actor.pk,
            "jamf",
            [{"external_id": "lockorder-race-ext", "serial_number": "LOCKORDER-RACE-SN", "name": "Ordered Update"}],
            upsert_results,
            upsert_errors,
            "discovery-upsert-lock-order",
        ),
    )
    holder_thread.start()
    upsert_started = False
    try:
        assert holder_ready.wait(timeout=15), "holder never acquired the asset lock"
        assert not holder_errors, holder_errors
        upsert_thread.start()
        upsert_started = True
        assert _wait_until_blocked("discovery-upsert-lock-order"), "upsert did not wait on the asset lock"
        assert not holder_errors, holder_errors
        try:
            with transaction.atomic():
                AssetDiscoveryLink.objects.select_for_update(nowait=True).get(pk=link.pk)
        except OperationalError as error:
            pytest.fail(f"upsert locked the discovery link before the asset: {error}")
    finally:
        release_holder.set()
        _join(holder_thread, "lock holder")
        if upsert_started:
            _join(upsert_thread, "upsert")

    assert not holder_errors, holder_errors
    assert not upsert_errors, upsert_errors
    assert upsert_results[0]["results"][0]["action"] == "update"
    asset.refresh_from_db()
    assert asset.name == "Ordered Update"


def test_upsert_racing_archive_reports_soft_deleted_match(discovery_env):
    tenant, actor, status = discovery_env
    asset = Asset.objects.create(
        tenant=tenant,
        name="Archive Race",
        serial_number="ARCHIVE-RACE-SN",
        asset_tag=f"RACE-{uuid4().hex[:8]}",
        status=status,
    )
    link = AssetDiscoveryLink.objects.create(tenant=tenant, asset=asset, source="jamf", external_id="archive-race-ext")

    archive_locked = threading.Event()
    release_archive = threading.Event()
    original_archive_rows = archive_services._archive_rows

    def paused_archive_rows(*args, **kwargs):
        archive_locked.set()
        assert release_archive.wait(timeout=10), "archive was not released"
        return original_archive_rows(*args, **kwargs)

    archive_results, archive_errors = [], []
    upsert_results, upsert_errors = [], []
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(archive_services, "_archive_rows", paused_archive_rows)
        archive_thread = threading.Thread(
            target=_archive_worker,
            args=(
                tenant.pk,
                actor.pk,
                asset.pk,
                archive_results,
                archive_errors,
                "discovery-archive-race",
            ),
        )
        archive_thread.start()
        assert archive_locked.wait(timeout=15), "archive never acquired the asset lock"
        upsert_thread = threading.Thread(
            target=_upsert_worker,
            args=(
                tenant.pk,
                actor.pk,
                "jamf",
                [{"external_id": "archive-race-ext", "name": "Upsert During Archive"}],
                upsert_results,
                upsert_errors,
                "discovery-upsert-archive-race",
            ),
        )
        upsert_thread.start()
        try:
            assert _wait_until_blocked("discovery-upsert-archive-race"), "upsert did not wait on the archive lock"
        finally:
            release_archive.set()
            _join(archive_thread, "archive")
            _join(upsert_thread, "upsert")

    assert not archive_errors, archive_errors
    assert not upsert_errors, upsert_errors
    assert archive_results[0].archived >= 1
    upsert_result = upsert_results[0]["results"][0]
    assert upsert_result["action"] == "conflict"
    assert upsert_result["conflict"]["code"] == "SOFT_DELETED_MATCH"
    archived_asset = Asset.all_objects.get(pk=asset.pk)
    archived_link = AssetDiscoveryLink.all_objects.get(pk=link.pk)
    assert archived_asset.deleted_at is not None
    assert archived_link.deleted_at is not None
    assert archived_asset.deleted_at <= timezone.now() + timezone.timedelta(days=1)


def _api_upsert_worker(url, token_key, payload, barrier, results, errors):
    close_old_connections()
    try:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token_key}")
        barrier.wait(timeout=10)
        response = client.post(url, data=payload, format="json")
        results.append((response.status_code, response.json()))
    except Exception as exc:  # report thread failures in the test thread
        errors.append(exc)
    finally:
        connections["default"].close()


def test_api_concurrent_identical_upserts_create_one_asset(discovery_env):
    tenant, actor, status = discovery_env
    token = Token.objects.create(user=actor, tenant=tenant)
    url = reverse("api:assets_api:asset-discovery-upsert")
    payload = {
        "source": "jamf",
        "default_status": status.slug,
        "items": [
            {
                "external_id": "api-race-ext-1",
                "serial_number": "API-RACE-SN-1",
                "name": "API Race Device",
            }
        ],
    }
    barrier = threading.Barrier(2)
    results, errors = [], []
    threads = [
        threading.Thread(
            target=_api_upsert_worker,
            args=(url, token.key, payload, barrier, results, errors),
            name=f"api-upsert-{index}",
        )
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        _join(thread, thread.name)

    assert not errors, errors
    assert [status_code for status_code, _response in results] == [200, 200]
    actions = [body["results"][0]["action"] for _status_code, body in results]
    assert "create" in actions
    assert set(actions) <= {"create", "update", "unchanged", "conflict"}
    for _status_code, body in results:
        result = body["results"][0]
        if result["action"] == "conflict":
            assert result["conflict"]["code"] == "CONCURRENT_WRITE"
    assert Asset.all_objects.filter(tenant=tenant).count() == 1
    asset = Asset.objects.get(tenant=tenant)
    assert asset.serial_number == "API-RACE-SN-1"
    assert asset.name == "API Race Device"
    assert asset.status_id == status.pk
    assert AssetDiscoveryLink.objects.filter(tenant=tenant, source="jamf").count() == 1
    link = AssetDiscoveryLink.objects.get(tenant=tenant, source="jamf")
    assert link.external_id == "api-race-ext-1"
