"""Persistence and validation tests for version-aware saved parcels."""

import json
import sqlite3

import pytest
from pydantic import ValidationError

from land_registry.models import SavedParcelCreateRequest, SavedParcelResponse, SavedParcelUpdateRequest
from land_registry.parcel_identity import build_source_key, parcel_identity_id, parcel_version_id
from land_registry.routers import api as api_router
from land_registry.sqlite_db import SQLiteDatabase


@pytest.fixture
def db(tmp_path):
    return SQLiteDatabase(db_path=str(tmp_path / "saved-parcels.sqlite"))


def test_saved_parcel_schema_and_crud_are_user_scoped(db):
    identity = parcel_identity_id(build_source_key("catasto", "RM-123"))
    version = parcel_version_id(identity, "2025-01")
    parcel = {
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-123",
        "national_reference": "RM-123",
        "parcel_identity_id": str(identity),
        "parcel_version_id": str(version),
        "dataset_version": "2025-01",
        "label": "Test parcel",
        "notes": None,
        "geometry": {"type": "Point", "coordinates": [12.5, 41.9]},
    }

    saved_id = db.save_parcel("user-a", parcel)
    saved = db.get_saved_parcel(saved_id, "user-a")

    assert saved["parcel_identity_id"] == str(identity)
    assert saved["parcel_version_id"] == str(version)
    assert saved["geometry"] == '{"type": "Point", "coordinates": [12.5, 41.9]}'
    assert db.get_saved_parcel(saved_id, "user-b") is None
    assert [item["id"] for item in db.get_saved_parcels("user-a")] == [saved_id]
    assert db.delete_saved_parcel(saved_id, "user-b") is False
    assert db.update_saved_parcel(saved_id, "user-b", label="No access") is False
    assert db.update_saved_parcel(saved_id, "user-a", label="Updated parcel") is True
    assert db.get_saved_parcel(saved_id, "user-a")["label"] == "Updated parcel"
    assert db.delete_saved_parcel(saved_id, "user-a") is True


def test_saved_parcel_shortlist_metadata_round_trips(db):
    parcel = {
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-SHORTLIST",
        "national_reference": "RM-SHORTLIST",
        "parcel_identity_id": "8e52ec0f-3a0f-5b20-af70-4ce7fb5c94b5",
        "parcel_version_id": None,
        "dataset_version": None,
        "label": "Shortlist parcel",
        "notes": "Call owner",
        "status": "researching",
        "priority": 5,
        "tags": ["urgent", "coastal"],
        "geometry": {"type": "Point", "coordinates": [12.5, 41.9]},
    }

    saved_id = db.save_parcel("user-a", parcel)
    saved = db.get_saved_parcel(saved_id, "user-a")

    assert saved["status"] == "researching"
    assert saved["priority"] == 5
    assert saved["tags"] == '["urgent", "coastal"]'

    assert db.update_saved_parcel(
        saved_id,
        "user-a",
        status="contacted",
        priority=3,
        notes="Left voicemail",
        tags=["owner", "follow-up"],
    )
    updated = db.get_saved_parcel(saved_id, "user-a")
    assert updated["status"] == "contacted"
    assert updated["priority"] == 3
    assert updated["notes"] == "Left voicemail"
    assert updated["tags"] == '["owner", "follow-up"]'


def test_saved_parcel_request_requires_non_snapshot_identity():
    with pytest.raises(ValidationError):
        SavedParcelCreateRequest(source="catasto")


def test_saved_parcel_identity_is_unique_when_dataset_version_is_unknown(db):
    parcel = {
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-UNKNOWN-VERSION",
        "national_reference": "RM-UNKNOWN-VERSION",
        "parcel_identity_id": "e6492ecf-9eca-5bbd-88f1-677fdabb3578",
        "parcel_version_id": None,
        "dataset_version": None,
        "label": None,
        "notes": None,
        "geometry": None,
    }

    db.save_parcel("user-a", parcel)
    with pytest.raises(sqlite3.IntegrityError):
        db.save_parcel("user-a", parcel)

    # A different user may save the same parcel independently.
    db.save_parcel("user-b", parcel)


def test_saved_parcel_request_preserves_legacy_reference():
    request = SavedParcelCreateRequest(
        source="catasto",
        national_reference="RM-0007",
        dataset_version="2025-01",
    )

    assert request.national_reference == "RM-0007"
    assert request.dataset_version == "2025-01"


def test_saved_parcel_update_requires_a_mutable_field():
    with pytest.raises(ValidationError):
        SavedParcelUpdateRequest()


def test_saved_parcel_update_accepts_shortlist_only_metadata():
    request = SavedParcelUpdateRequest(status="researching", priority=4, tags="solar, follow-up")

    assert request.status == "researching"
    assert request.priority == 4
    assert request.tags == ["solar", "follow-up"]


def test_saved_parcel_collection_contract_uses_configured_statuses_and_summary(monkeypatch):
    monkeypatch.setenv(
        "SAVED_PARCEL_STATUS_VOCABULARY_JSON",
        json.dumps(
            [
                {"value": "triage", "label": "Triage", "is_initial": True, "is_active": True},
                {"value": "discarded", "label": "Discarded", "is_active": False},
            ]
        ),
    )
    row = {
        "id": 42,
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-LEGACY",
        "national_reference": None,
        "parcel_identity_id": "8e52ec0f-3a0f-5b20-af70-4ce7fb5c94b5",
        "parcel_version_id": None,
        "dataset_version": None,
        "label": "Legacy saved parcel",
        "notes": "Needs review",
        "status": None,
        "priority": 2,
        "tags": '["legacy", "review"]',
        "geometry": '{"type": "Point", "coordinates": [12.5, 41.9]}',
        "created_at": "2026-09-13 10:00:00",
        "updated_at": "2026-09-13T11:00:00Z",
    }

    item = api_router._saved_parcel_row_to_response(row)
    summary = api_router._saved_parcel_summary([item, {"status": "discarded"}])

    assert item["status"] == "triage"
    assert item["tags"] == ["legacy", "review"]
    assert item["geometry"] == {"type": "Point", "coordinates": [12.5, 41.9]}
    assert item["created_at"] == "2026-09-13T10:00:00Z"
    assert item["updated_at"] == "2026-09-13T11:00:00Z"
    assert summary == {
        "total": 2,
        "by_status": {"triage": 1, "discarded": 1},
        "active_total": 1,
        "favorites_total": 0,
    }


@pytest.mark.asyncio
async def test_saved_parcel_active_hazard_filter_attaches_only_matching_rows(monkeypatch):
    rows = [
        {
            "id": 1,
            "source": "catasto",
            "source_key": "CATASTO|REF=RM-HAZARD",
            "national_reference": "RM-HAZARD",
            "status": "researching",
            "geometry": None,
        },
        {
            "id": 2,
            "source": "catasto",
            "source_key": "CATASTO|REF=RM-CLEAR",
            "national_reference": "RM-CLEAR",
            "status": "new",
            "geometry": None,
        },
    ]

    async def fake_active_hazard(row):
        if row["national_reference"] == "RM-HAZARD":
            return {
                "type": "dpc_criticality",
                "label": "ALLERTA GIALLA",
                "issue_time": "2026-09-13T12:00:00Z",
            }
        return None

    monkeypatch.setattr(api_router, "_saved_parcel_active_hazard", fake_active_hazard)

    items = await api_router._saved_parcel_response_items(rows, active_hazard_only=True)

    assert [item["national_reference"] for item in items] == ["RM-HAZARD"]
    assert items[0]["active_hazard"] == {
        "type": "dpc_criticality",
        "label": "ALLERTA GIALLA",
        "issue_time": "2026-09-13T12:00:00Z",
    }


def test_dpc_topojson_decoder_handles_transform_and_reversed_arcs():
    topology = {
        "type": "Topology",
        "transform": {"scale": [0.1, 0.1], "translate": [12.0, 41.0]},
        "objects": {
            "zones": {
                "type": "GeometryCollection",
                "geometries": [
                    {
                        "type": "Polygon",
                        "arcs": [[0]],
                        "properties": {"Nome zona": "Quantized zone"},
                    }
                ],
            }
        },
        "arcs": [
            [[0, 0], [10, 0], [0, 10], [-10, 0], [0, -10]],
        ],
    }

    features = api_router._topojson_features(topology)
    reversed_arc = api_router._topojson_arc_points(topology, -1)

    assert features == [
        {
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[12.0, 41.0], [13.0, 41.0], [13.0, 42.0], [12.0, 42.0], [12.0, 41.0]]
                ],
            },
            "properties": {"Nome zona": "Quantized zone"},
        }
    ]
    assert reversed_arc == [[12.0, 41.0], [12.0, 42.0], [13.0, 42.0], [13.0, 41.0], [12.0, 41.0]]


def test_dpc_bulletin_hazard_intersects_saved_parcel_geometry(monkeypatch):
    bulletin = {
        "source": "DPC",
        "stamp": "Bollettino 2026-09-13 12:00",
        "today_zones": {
            "type": "Topology",
            "objects": {
                "zones": {
                    "type": "GeometryCollection",
                    "geometries": [
                        {
                            "type": "Polygon",
                            "arcs": [[0]],
                            "properties": {
                                "Nome zona": "Zona test",
                                "Rappresentata nella mappa": "ALLERTA GIALLA",
                            },
                        }
                    ],
                }
            },
            "arcs": [
                [[12.0, 41.0], [13.0, 41.0], [13.0, 42.0], [12.0, 42.0], [12.0, 41.0]]
            ],
        },
    }
    monkeypatch.setattr(api_router.stats_service, "get_criticality_bulletin", lambda: bulletin)
    # Keep this geometry contract independent of the historical fixture's age.
    monkeypatch.setattr(api_router, "_alert_timestamp_is_fresh", lambda *_args, **_kwargs: True)

    hazard = api_router._active_bulletin_hazard({"type": "Point", "coordinates": [12.5, 41.5]})

    assert hazard["type"] == "dpc_criticality"
    assert hazard["zone"] == "Zona test"
    assert hazard["issue_time"] == "Bollettino 2026-09-13 12:00"


@pytest.mark.asyncio
async def test_saved_parcel_firms_match_uses_parcel_distance_and_reports_nearest_observation(monkeypatch):
    from shapely.geometry import Polygon

    monkeypatch.setenv("LAND_REGISTRY_FIRMS_ALERT_RADIUS_KM", "25")
    monkeypatch.setattr(api_router.stats_service, "get_criticality_bulletin", lambda: None)
    class IdentityMetricTransformer:
        @staticmethod
        def transform(lng, lat):
            return float(lng), float(lat)

    parcel_metric = Polygon([(-50, -50), (50, -50), (50, 50), (-50, 50), (-50, -50)])
    monkeypatch.setattr(
        api_router,
        "_project_geometry_to_local_meters",
        lambda _geometry: (parcel_metric, IdentityMetricTransformer(), 0.0, 0.0),
    )
    monkeypatch.setattr(
        api_router.stats_service,
        "get_active_fires",
        lambda radius_km, lat, lng: {
            "source": "NASA FIRMS VIIRS",
            "source_url": "https://firms.modaps.eosdis.nasa.gov/map/",
            "detections": [
                {"latitude": 100, "longitude": 0, "acq_date": "2026-12-05", "acq_time": "0812"},
                {"latitude": 200, "longitude": 0, "acq_date": "2026-12-05", "acq_time": "0818"},
                {"latitude": 26000, "longitude": 0, "acq_date": "2026-12-05", "acq_time": "0830"},
            ],
        },
    )
    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(api_router.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(api_router, "_alert_timestamp_is_fresh", lambda *_args, **_kwargs: True)
    geometry = {"type": "Polygon", "coordinates": []}

    hazard = await api_router._saved_parcel_active_hazard({"geometry": geometry})

    assert hazard["type"] == "firms_fire"
    assert hazard["count"] == 2
    assert hazard["match_method"] == "parcel_geometry_distance"
    assert hazard["distance_km"] < hazard["radius_km"] == 25.0
    assert hazard["observed_at"]
    assert hazard["source_record_url"] == "https://firms.modaps.eosdis.nasa.gov/map/"

    matched_events = await api_router._saved_parcel_active_hazards(
        {"geometry": geometry}, include_all_fires=True
    )
    fire_events = [item for item in matched_events if item["type"] == "firms_fire"]
    assert len(fire_events) == 2
    assert fire_events[0]["source_event_id"] != fire_events[1]["source_event_id"]

    monkeypatch.setenv("LAND_REGISTRY_FIRMS_ALERT_RADIUS_KM", "1")
    monkeypatch.setattr(
        api_router.stats_service,
        "get_active_fires",
        lambda *_args: {
            "source": "NASA FIRMS VIIRS",
            "detections": [{"latitude": 5000, "longitude": 0, "acq_date": "2026-12-05", "acq_time": "0812"}],
        },
    )
    assert await api_router._saved_parcel_active_hazard({"geometry": geometry}) is None


def test_alert_timestamp_freshness_accepts_current_and_rejects_stale_observations():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    assert api_router._alert_timestamp_is_fresh(now.isoformat(), max_age_hours=48) is True
    assert api_router._alert_timestamp_is_fresh(
        (now - timedelta(days=4)).isoformat(), max_age_hours=48
    ) is False


def test_saved_parcel_favorite_flag_defaults_off_and_round_trips(db):
    parcel = {
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-FAVORITE",
        "national_reference": "RM-FAVORITE",
        "parcel_identity_id": "0b0f6a25-3b0e-5c5e-8d2f-6a3f0f5d1a11",
        "parcel_version_id": None,
        "dataset_version": None,
        "label": "Favourite parcel",
    }

    plain_id = db.save_parcel("user-a", parcel)
    assert db.get_saved_parcel(plain_id, "user-a")["is_favorite"] == 0

    other = {**parcel, "parcel_identity_id": "6f1d4a0e-1c2b-5d3a-9e4f-7b8c9d0e1f22", "is_favorite": True}
    favorite_id = db.save_parcel("user-a", other)
    assert db.get_saved_parcel(favorite_id, "user-a")["is_favorite"] == 1

    # False is a real value, not "no change": un-favouriting must persist.
    assert db.update_saved_parcel(favorite_id, "user-a", is_favorite=False) is True
    assert db.get_saved_parcel(favorite_id, "user-a")["is_favorite"] == 0
    assert db.update_saved_parcel(favorite_id, "user-a", is_favorite=True) is True
    assert db.get_saved_parcel(favorite_id, "user-a")["is_favorite"] == 1

    # Ownership still applies to the new field.
    assert db.update_saved_parcel(favorite_id, "user-b", is_favorite=False) is False
    assert db.get_saved_parcel(favorite_id, "user-a")["is_favorite"] == 1


def test_saved_parcel_favorite_column_is_added_to_existing_databases(tmp_path):
    path = str(tmp_path / "legacy.sqlite")
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE saved_parcels (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, source TEXT NOT NULL,
            source_key TEXT, national_reference TEXT, parcel_identity_id TEXT, parcel_version_id TEXT,
            dataset_version TEXT, label TEXT, notes TEXT, status TEXT NOT NULL DEFAULT 'new',
            priority INTEGER, tags TEXT DEFAULT '[]', geometry TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    connection.execute("INSERT INTO saved_parcels (user_id, source, label) VALUES ('user-a', 'catasto', 'Legacy')")
    connection.commit()
    connection.close()

    migrated = SQLiteDatabase(db_path=path)
    rows = migrated.get_saved_parcels("user-a")
    assert [row["label"] for row in rows] == ["Legacy"]
    assert rows[0]["is_favorite"] == 0
    assert rows[0]["hazard_alerts_opt_in"] == 0


def test_saved_parcel_favorite_contract():
    assert SavedParcelUpdateRequest(is_favorite=False).is_favorite is False
    assert SavedParcelCreateRequest(source="cadastral", national_reference="G273_000900.1", is_favorite=True).is_favorite

    legacy_row = {"id": 1, "source": "cadastral", "national_reference": "G273_000900.1", "is_favorite": None}
    assert api_router._saved_parcel_row_to_response(legacy_row)["is_favorite"] is False
    assert api_router._saved_parcel_row_to_response({**legacy_row, "is_favorite": 1})["is_favorite"] is True

    summary = api_router._saved_parcel_summary([{"status": "new", "is_favorite": True}, {"status": "new"}])
    assert summary["favorites_total"] == 1


def test_hazard_alert_preference_is_per_parcel_and_defaults_to_opt_out(db):
    create_field = SavedParcelCreateRequest.model_fields.get("hazard_alerts_opt_in")
    update_field = SavedParcelUpdateRequest.model_fields.get("hazard_alerts_opt_in")
    response_field = SavedParcelResponse.model_fields.get("hazard_alerts_opt_in")

    assert create_field is not None, "saved parcels need an explicit fire/criticality alert preference"
    assert update_field is not None, "users must be able to change the preference after saving"
    assert response_field is not None, "the UI must read back the saved preference"
    assert create_field.default is False
    assert response_field.default is False

    parcel = {
        "source": "catasto",
        "source_key": "CATASTO|REF=RM-ALERT-PREFERENCE",
        "national_reference": "RM-ALERT-PREFERENCE",
        "parcel_identity_id": "4e89dd62-3b73-47d1-84e3-7ac243dcb8a4",
        "parcel_version_id": None,
        "dataset_version": None,
        "label": "Alert preference parcel",
    }
    plain = {
        **parcel,
        "source_key": "CATASTO|REF=RM-ALERT-PREFERENCE-DEFAULT",
        "national_reference": "RM-ALERT-PREFERENCE-DEFAULT",
        "parcel_identity_id": "5f89dd62-3b73-47d1-84e3-7ac243dcb8a4",
        "label": "Default opt-out parcel",
    }
    plain_id = db.save_parcel("user-a", plain)
    assert bool(db.get_saved_parcel(plain_id, "user-a")["hazard_alerts_opt_in"]) is False

    saved_id = db.save_parcel("user-a", {**parcel, "hazard_alerts_opt_in": True})
    assert bool(db.get_saved_parcel(saved_id, "user-a")["hazard_alerts_opt_in"]) is True
    assert db.get_saved_parcel(saved_id, "user-b") is None
    assert db.update_saved_parcel(saved_id, "user-a", hazard_alerts_opt_in=False) is True
    assert bool(db.get_saved_parcel(saved_id, "user-a")["hazard_alerts_opt_in"]) is False
