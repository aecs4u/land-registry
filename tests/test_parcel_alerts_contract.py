"""WP5 contracts for opt-in, event de-duplication, and source freshness.

The matcher is deliberately tested with parcel-matched source events so these
cases stay independent of the geometry readers. The production implementation
should expose this deterministic boundary from ``land_registry.parcel_alerts``.
"""

from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from land_registry.legal_pages import PAGE_KEYS
from land_registry.main import app


def _evaluate(saved_parcels, candidates, previous_keys=()):
    alerts = import_module("land_registry.parcel_alerts")
    return alerts.evaluate_alert_candidates(saved_parcels, candidates, previous_keys)


def _saved_parcel(*, opted_in=True):
    return {
        "id": 71,
        "user_id": "user-a",
        "hazard_alerts_opt_in": opted_in,
        "national_reference": "H199_010100.2",
    }


def _candidate(
    *,
    source="dpc",
    severity="orange",
    event_id="DPC-2026-12-05-zone-7",
    fresh=True,
    distance_km=None,
    source_record_url="https://protezione-civile.example/bulletins/7",
):
    return {
        "saved_parcel_id": 71,
        "source": source,
        "source_event_id": event_id,
        "severity": severity,
        "observed_at": "2026-12-05T08:00:00+00:00",
        "source_fresh": fresh,
        "distance_km": distance_km,
        "source_record_url": source_record_url,
    }


def _request(path="/notifications"):
    raw_path = path.encode("utf-8")
    return Request({
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    })


def test_alerts_are_created_only_for_parcels_with_explicit_opt_in():
    result = _evaluate([_saved_parcel(opted_in=False)], [_candidate()])

    assert result["notifications"] == []


def test_repeated_source_event_is_idempotent_but_severity_change_is_new():
    prior = [{
        "saved_parcel_id": 71,
        "source": "dpc",
        "source_event_id": "DPC-2026-12-05-zone-7",
        "severity": "orange",
    }]

    same = _evaluate([_saved_parcel()], [_candidate(severity="orange")], prior)
    changed = _evaluate([_saved_parcel()], [_candidate(severity="red")], prior)

    assert same["notifications"] == []
    assert len(changed["notifications"]) == 1
    assert changed["notifications"][0]["severity"] == "red"


def test_alert_carries_parcel_source_record_and_observation_time():
    result = _evaluate([_saved_parcel()], [_candidate()])

    notification = result["notifications"][0]
    assert notification["parcel_reference"] == "H199_010100.2"
    assert notification["source_event_id"] == "DPC-2026-12-05-zone-7"
    assert notification["source_record_url"] == "https://protezione-civile.example/bulletins/7"
    assert notification["observed_at"] == "2026-12-05T08:00:00+00:00"


def test_alert_candidates_respect_dpc_severity_threshold_for_matched_events():
    candidates = [
        _candidate(source="firms", severity="fire", event_id="FIRMS-near", distance_km=24.9),
        _candidate(source="dpc", event_id="DPC-yellow", severity="yellow"),
        _candidate(source="dpc", event_id="DPC-red", severity="red"),
    ]

    result = _evaluate([_saved_parcel()], candidates)

    assert {item["source_event_id"] for item in result["notifications"]} == {
        "FIRMS-near",
        "DPC-red",
    }


def test_stale_source_is_reported_as_stale_and_never_as_clear():
    result = _evaluate([_saved_parcel()], [_candidate(fresh=False)])

    assert result["notifications"] == []
    assert result["source_status"]["dpc"] == "stale"
    assert result["parcel_status"]["71"]["dpc"]["status"] == "stale"
    assert result.get("no_hazard") is not True


def test_partial_source_coverage_is_not_reported_as_no_hazard():
    partial = _candidate(fresh=True)
    partial["source_coverage"] = "partial"
    result = _evaluate([_saved_parcel()], [partial])

    assert result.get("no_hazard") is not True
    assert result["source_status"]["dpc"] != "current"
    assert result["parcel_status"]["71"]["dpc"]["status"] == "partial"
    assert len(result["notifications"]) == 1


@pytest.mark.asyncio
async def test_unknown_freshness_is_preserved_instead_of_being_called_stale(monkeypatch):
    alerts = import_module("land_registry.parcel_alerts")
    api = import_module("land_registry.routers.api")

    async def active_hazards(_parcel, *, bulletin=None, include_all_fires=False, include_source_status=False):
        assert include_all_fires is True
        assert include_source_status is True
        return [{
            "type": "firms_fire",
            "source_event_id": "FIRMS-unknown-time",
            "severity": "fire",
            "source_fresh": None,
        }]

    monkeypatch.setattr(api, "_saved_parcel_active_hazards", active_hazards)
    candidates = await alerts._candidates_for_parcel(_saved_parcel())

    assert candidates[0]["source_fresh"] is None
    result = _evaluate([_saved_parcel()], candidates)
    assert result["parcel_status"]["71"]["firms"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_alert_job_reports_run_health_for_empty_opt_in_set(monkeypatch):
    alerts = import_module("land_registry.parcel_alerts")

    async def no_saved_parcels():
        return []

    monkeypatch.setattr(alerts, "PARCEL_ALERTS_ENABLED", True)
    monkeypatch.setattr(alerts, "_saved_parcels_with_opt_in", no_saved_parcels)
    result = await alerts.process_saved_parcel_alerts()

    assert result["saved_parcels"] == 0
    assert result["lookup_failures"] == 0
    assert result["notification_write_failures"] == 0
    assert result["run_started_at"] <= result["run_completed_at"]
    assert result["duration_seconds"] >= 0


def test_missing_source_matches_remain_unknown_not_clear():
    result = _evaluate([_saved_parcel()], [])

    assert result["notifications"] == []
    assert result["parcel_status"]["71"]["dpc"]["status"] == "unknown"
    assert result["parcel_status"]["71"]["firms"]["status"] == "unknown"
    assert result["no_hazard"] is None


@pytest.mark.asyncio
async def test_alert_feed_evaluation_persists_user_parcel_status_without_clear_claim(monkeypatch):
    alerts = import_module("land_registry.parcel_alerts")
    database = import_module("land_registry.database")

    class StatusDB:
        def __init__(self):
            self.calls = []

        async def fetchrow(self, query, payload, parcel_id):
            self.calls.append((query, payload, parcel_id))
            return {"id": parcel_id}

    db = StatusDB()
    monkeypatch.setattr(database, "get_async_db", lambda: db)
    state = {
        "dpc": {"status": "stale", "freshness": "stale", "coverage": "full"},
        "firms": {"status": "unknown", "freshness": "unknown", "coverage": "unknown"},
    }

    updated = await alerts._persist_source_status({"71": state})

    assert updated == 1
    query, payload, parcel_id = db.calls[0]
    assert "hazard_alerts_opt_in IS TRUE" in query
    assert parcel_id == 71
    import json
    stored = json.loads(payload)
    assert stored["sources"]["dpc"]["status"] == "stale"
    assert stored["no_hazard"] is None
    assert stored["checked_at"]


@pytest.mark.asyncio
async def test_sqlite_saved_parcels_cannot_accept_an_alert_opt_in(monkeypatch):
    from land_registry.models import SavedParcelCreateRequest
    from land_registry.routers import api

    monkeypatch.setattr(api, "PARCEL_ALERTS_ENABLED", True)
    monkeypatch.setattr(api, "_saved_parcels_use_postgres", lambda: False)
    request = SavedParcelCreateRequest(
        source="catasto",
        national_reference="RM-ALERT-UNSUPPORTED",
        hazard_alerts_opt_in=True,
    )

    with pytest.raises(HTTPException) as error:
        await api.create_saved_parcel(request, user=SimpleNamespace(id="user-a"))

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "parcel_alerts_require_postgres"


@pytest.mark.asyncio
async def test_disabled_alert_gate_stops_matching_and_rejects_opt_in(monkeypatch):
    from land_registry.models import SavedParcelCreateRequest
    from land_registry.routers import api

    alerts = import_module("land_registry.parcel_alerts")

    async def must_not_read():
        raise AssertionError("saved parcels must not be read while alerts are gated")

    monkeypatch.setattr(alerts, "PARCEL_ALERTS_ENABLED", False)
    monkeypatch.setattr(api, "PARCEL_ALERTS_ENABLED", False)
    monkeypatch.setattr(alerts, "_saved_parcels_with_opt_in", must_not_read)

    result = await alerts.process_saved_parcel_alerts()
    assert result["status"] == "disabled"
    assert result["notifications_created"] == 0

    request = SavedParcelCreateRequest(
        source="catasto", national_reference="RM-ALERT-GATED", hazard_alerts_opt_in=True
    )
    with pytest.raises(HTTPException) as error:
        await api.create_saved_parcel(request, user=SimpleNamespace(id="user-a"))
    assert error.value.detail["code"] == "parcel_alerts_disabled"


@pytest.mark.asyncio
async def test_notifications_page_without_a_store_does_not_claim_an_empty_inbox(monkeypatch):
    api = import_module("land_registry.routers.api")
    from land_registry.main import notifications_page

    monkeypatch.setattr(api, "_saved_parcels_use_postgres", lambda: False)
    page = await notifications_page(_request(), user=SimpleNamespace(id="user-a"))
    body = page.body.decode()

    assert page.status_code == 200
    assert "non sono disponibili" in body or "not available" in body
    assert "No notifications yet" not in body and "Non ci sono ancora notifiche" not in body


def test_notifications_page_route_remains_registered():
    assert "notifications" not in PAGE_KEYS, "the empty static legal-page placeholder must not be restored"
    assert any(
        getattr(route, "path", None) == "/notifications"
        and "GET" in (getattr(route, "methods", None) or set())
        for route in app.routes
    ), "a data-backed notifications page must replace the old static placeholder route"

    paths = app.openapi()["paths"]
    assert "401" in paths["/api/v1/notifications"]["get"]["responses"]
    assert "401" in paths["/api/v1/notifications/{notification_id}/read"]["patch"]["responses"]


class _NotificationsDB:
    def __init__(self):
        self.rows = [
            {
                "id": 9,
                "user_id": "user-a",
                "title": "Orange DPC criticality zone near saved parcel",
                "message": "Bulletin zone 7. Observed: 2026-12-05T08:00:00+00:00.",
                "notification_type": "system",
                "priority": "high",
                "is_read": False,
                "is_archived": False,
                "action_url": "/map?parcel=H199_010100.2",
                "action_label": "Open parcel",
                "extra_data": {
                    "kind": "parcel_hazard_alert",
                    "parcel_reference": "H199_010100.2",
                    "source": "dpc",
                    "source_event_id": "DPC-2026-12-05-zone-7",
                    "source_record_url": "https://protezione-civile.example/bulletins/7",
                    "observed_at": "2026-12-05T08:00:00+00:00",
                },
                "created_at": "2026-12-05T08:02:00+00:00",
                "read_at": None,
            },
        ]

    async def fetch(self, _query, user_id, *options):
        unread_only = options[0] if options else False
        limit = options[1] if len(options) > 1 else 100
        return [
            row for row in self.rows
            if row["user_id"] == user_id
            and row["is_archived"] is False
            and (not unread_only or row["is_read"] is False)
        ][:limit]

    async def fetchrow(self, _query, read_at, notification_id, user_id):
        row = next((
            item for item in self.rows
            if item["id"] == notification_id and item["user_id"] == user_id
        ), None)
        if row is None:
            return None
        row["is_read"] = True
        row["read_at"] = read_at
        return {"id": row["id"], "is_read": row["is_read"], "read_at": read_at}


@pytest.mark.asyncio
async def test_notifications_api_and_page_are_user_scoped_and_link_to_the_event(monkeypatch):
    notifications = import_module("land_registry.routers.notifications")
    from land_registry.main import notifications_page

    db = _NotificationsDB()
    monkeypatch.setattr(notifications, "_db", lambda: db)
    user_a = SimpleNamespace(id="user-a")
    user_b = SimpleNamespace(id="user-b")
    owner_list = await notifications.list_notifications(unread_only=True, limit=100, user=user_a)
    owner_page = await notifications_page(_request(), user=user_a)
    owner_read = await notifications.mark_notification_read(9, user=user_a)
    other_list = await notifications.list_notifications(unread_only=False, limit=100, user=user_b)
    other_page = await notifications_page(_request(), user=user_b)

    with pytest.raises(HTTPException) as other_read:
        await notifications.mark_notification_read(9, user=user_b)

    assert owner_list["items"][0]["extra_data"]["source_event_id"] == "DPC-2026-12-05-zone-7"
    assert owner_list["items"][0]["extra_data"]["observed_at"]
    assert "H199_010100.2" in owner_page.body.decode()
    assert "2026-12-05T08:00:00+00:00" in owner_page.body.decode()
    assert "/map?parcel=H199_010100.2" in owner_page.body.decode()
    assert "protezione-civile.example/bulletins/7" in owner_page.body.decode()
    assert owner_read["is_read"] is True
    assert other_list["items"] == []
    assert "DPC criticality zone" not in other_page.body.decode()
    assert other_read.value.status_code == 404
