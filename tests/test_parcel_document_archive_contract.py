"""WP1 regression and acceptance contracts for parcel documents."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from land_registry.main import app
from land_registry.routers import documents as document_router

ARCHIVE_ROUTES = {
    "/api/v1/documents/types": {"get"},
    "/api/v1/documents/{type}/{reference}": {"post"},
    "/api/v1/documents": {"get"},
    "/api/v1/documents/{id}/pdf": {"get"},
    "/api/v1/documents/{id}": {"delete"},
}


def _request(path="/api/v1/documents"):
    raw_path = path.encode("utf-8")
    return Request({
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "query_string": b"",
        "headers": [(b"host", b"test"), (b"accept-language", b"en")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    })


def test_document_catalogue_and_archive_routes_are_registered():
    paths = app.openapi()["paths"]
    missing = {
        path: sorted(methods - set(paths.get(path, {})))
        for path, methods in ARCHIVE_ROUTES.items()
        if not methods <= set(paths.get(path, {}))
    }

    assert not missing, f"document catalogue/archive routes missing: {missing}"
    assert "/api/v1/enrichment/parcel/dossier/{national_reference}" in paths, (
        "the existing dossier endpoint must remain as the identity-document alias"
    )
    assert any(
        getattr(route, "path", None) == "/documents/{type}"
        and "GET" in (getattr(route, "methods", None) or set())
        for route in app.routes
    ), (
        "document type landing page route is missing"
    )

    list_parameters = paths["/api/v1/documents"]["get"].get("parameters", [])
    assert any(
        parameter.get("name") == "parcel_reference"
        and parameter.get("in") == "query"
        for parameter in list_parameters
    ), "the archive list must support filtering by parcel reference"


def test_archive_operations_document_auth_and_not_found_responses():
    paths = app.openapi()["paths"]
    expected = [
        ("get", "/api/v1/documents"),
        ("post", "/api/v1/documents/{type}/{reference}"),
        ("get", "/api/v1/documents/{id}/pdf"),
        ("delete", "/api/v1/documents/{id}"),
    ]
    for method, path in expected:
        responses = paths[path][method]["responses"]
        assert "401" in responses, f"{method.upper()} {path} must require an authenticated user"
    assert "404" in paths["/api/v1/documents/{id}/pdf"]["get"]["responses"]
    assert "404" in paths["/api/v1/documents/{id}"]["delete"]["responses"]


def test_catalogue_and_generation_publish_validation_contracts():
    paths = app.openapi()["paths"]
    assert "200" in paths["/api/v1/documents/types"]["get"]["responses"]
    generation = paths["/api/v1/documents/{type}/{reference}"]["post"]
    assert "422" in generation["responses"], "missing or invalid document inputs must be rejected"
    assert "requestBody" in generation, "document generation must validate an explicit input payload"


@pytest.mark.asyncio
async def test_catalogue_lists_registered_types_and_missing_inputs_block_generation():
    from land_registry.documents.registry import missing_inputs
    from land_registry.routers.documents import DocumentGenerationRequest, list_document_types

    payload = await list_document_types(_request("/api/v1/documents/types"))
    items = payload if isinstance(payload, list) else payload.get("types", payload.get("items", []))
    by_id = {item.get("id"): item for item in items}
    required = {"identita-particella", "rischio-sito", "stima-valore", "fotovoltaico", "dossier-acquisto"}
    assert required <= set(by_id)
    for type_id in required:
        document_type = by_id[type_id]
        assert document_type.get("title")
        assert document_type.get("purpose")
        assert document_type.get("audience")
        assert document_type.get("page_range")
        assert document_type.get("limits")
        assert document_type.get("sections")
        assert isinstance(document_type.get("required_inputs"), list)
    assert set(missing_inputs("stima-valore", {})) == {
        "surface_sqm", "surface_basis", "property_type", "zone", "conservation_state", "confirmed",
    }
    assert missing_inputs("stima-valore", {
        "surface_sqm": 80,
        "surface_basis": "commercial",
        "property_type": "residential-apartment",
        "zone": "B31",
        "conservation_state": "normal",
        "confirmed": True,
    }) == []

    with pytest.raises(HTTPException) as missing:
        await document_router.generate_document(
            "stima-valore",
            "G273_000900.3205",
            _request(),
            DocumentGenerationRequest(inputs={}),
            user=SimpleNamespace(id="archive-contract-user"),
        )
    assert missing.value.status_code == 422
    assert "surface" in missing.value.detail.lower()
    assert "property type" in missing.value.detail.lower()


def test_client_email_delivery_stays_unavailable_until_product_decisions_are_made():
    paths = app.openapi()["paths"]
    assert not any(path.startswith("/api/v1/documents/") and "email" in path.lower() for path in paths)


class _ArchiveConnection:
    def __init__(self, database):
        self.database = database

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def transaction(self):
        return self

    async def execute(self, query, *args):
        if "SET delete_requested = TRUE" in query:
            document_id, owner_id = args
            row = self.database.rows.get(document_id)
            if row and row["owner_user_id"] == owner_id:
                row["delete_requested"] = True
        if "DELETE FROM parcel_document_archives" in query:
            document_id, owner_id = args
            row = self.database.rows.get(document_id)
            if row and row["owner_user_id"] == owner_id:
                self.database.rows.pop(document_id)
        return "OK"

    async def fetchrow(self, query, *args):
        if "FROM canonical_cadastral_parcels" in query:
            return None
        if "FOR UPDATE" in query and "FROM parcel_document_archives" in query:
            assert "owner_user_id = $2" in query
            return self.database.ready_row(*args)
        if "UPDATE parcel_document_archives" not in query or "SET canonical_document_id" not in query:
            raise AssertionError(f"unexpected connection query: {query}")
        (canonical_id, snapshot, versions, calculation_versions, source_dates,
         digest, key, size, document_id, owner_id) = args
        row = self.database.rows.get(document_id)
        if not row or row["owner_user_id"] != owner_id:
            return None
        row.update({
            "canonical_document_id": str(canonical_id),
            "snapshot": snapshot,
            "dataset_versions": versions,
            "calculation_versions": calculation_versions,
            "source_dates": source_dates,
            "content_sha256": digest,
            "storage_key": key,
            "size_bytes": size,
            "status": "ready",
            "updated_at": datetime.now(UTC).isoformat(),
        })
        return dict(row)


class _ArchiveDB:
    """Small asyncpg-shaped fake to exercise the real archive HTTP handlers."""

    def __init__(self):
        self.rows = {}
        self.next_id = 1

    def ready_row(self, document_id, owner_id):
        row = self.rows.get(document_id)
        if row and row["owner_user_id"] == owner_id and row["status"] == "ready":
            return dict(row)
        return None

    async def fetchrow(self, query, *args):
        if "INSERT INTO parcel_document_archives" in query:
            owner_id, reference, type_id, title, inputs, report_id, renderer, template, key = args
            if any(row["owner_user_id"] == owner_id and row["idempotency_key"] == key for row in self.rows.values()):
                return None
            row = {
                "id": self.next_id,
                "owner_user_id": owner_id,
                "parcel_reference": reference,
                "document_type": type_id,
                "title": title,
                "inputs": inputs,
                "snapshot": "{}",
                "dataset_versions": "{}",
                "report_id": report_id,
                "renderer_version": renderer,
                "template_version": template,
                "content_sha256": None,
                "storage_key": None,
                "size_bytes": None,
                "status": "pending",
                "idempotency_key": key,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self.rows[self.next_id] = row
            self.next_id += 1
            return dict(row)

        if "SELECT * FROM parcel_document_archives WHERE owner_user_id = $1 AND idempotency_key = $2" in query:
            owner_id, key = args
            return next((
                dict(row) for row in self.rows.values()
                if row["owner_user_id"] == owner_id and row["idempotency_key"] == key
            ), None)

        flat = " ".join(query.split())
        if "SELECT * FROM parcel_document_archives WHERE id = $1 AND owner_user_id = $2" in flat:
            # Expired or delete-requested archives must never be downloadable.
            assert "delete_requested IS FALSE" in flat and "expires_at > CURRENT_TIMESTAMP" in flat
            return self.ready_row(*args)

        raise AssertionError(f"unexpected database query: {query}")

    async def fetch(self, query, owner_id, reference):
        assert "owner_user_id = $1" in query
        return [
            dict(row) for row in sorted(
                self.rows.values(), key=lambda item: (item["created_at"], item["id"]), reverse=True
            )
            if row["owner_user_id"] == owner_id
            and row["status"] == "ready"
            and (reference is None or row["parcel_reference"] == reference)
        ][:200]

    async def execute(self, query, document_id, owner_id):
        if "SET status = 'failed'" in query:
            row = self.rows.get(document_id)
            if row and row["owner_user_id"] == owner_id:
                row["status"] = "failed"
        return "OK"

    def get_connection(self):
        return _ArchiveConnection(self)


def _wire_archive_backend(monkeypatch, *, upload_failure=False):
    from land_registry import parcel_dossier, parcel_retention, storage
    from land_registry.routers import documents, enrichment

    database = _ArchiveDB()
    objects = {}
    calls = {"build": 0, "upload": 0}
    monkeypatch.setattr(documents, "_db", lambda: database)
    # The release gate is off in code; these contracts cover the enabled path.
    monkeypatch.setattr(documents, "DOCUMENT_ARCHIVE_ENABLED", True)

    async def nothing_expired(**_kwargs):
        return {"selected": 0, "deleted": 0, "failed": 0}

    monkeypatch.setattr(parcel_retention, "purge_expired_document_archives", nothing_expired)

    async def parcel_for_reference(_reference, id=None):
        return {
            "type": "Feature",
            "properties": {
                "national_cadastral_reference": "H501A048600.D",
                "municipality_name": "Roma",
                "computed_area_sqm": 120,
                "source_release": "fixture-2026-12",
            },
            "geometry": None,
        }

    async def gather_inputs(reference, parcel):
        return {"parcel": parcel, "reference": reference, "solar": {"available": False}}

    def build_dossier(_inputs, **kwargs):
        calls["build"] += 1
        return ({
            "document_type": kwargs["document_type"],
            "locale": "en",
            "sections": [{
                "id": "cadastre",
                "title": "Cadastre",
                "blocks": [{"type": "kv", "rows": [["Parcel area", "120 m²"], ["Missing", None]]}],
            }],
        }, {})

    async def render_pdf(_variables, _files):
        return b"%PDF-deterministic-fixture"

    async def upload_file(content, filename, **_kwargs):
        calls["upload"] += 1
        if upload_failure:
            raise RuntimeError("fixture storage failure")
        key = f"test/{filename}"
        objects[key] = content
        return SimpleNamespace(success=True, key=key)

    async def download_file(key):
        return objects[key]

    async def delete_file(key):
        return objects.pop(key, None) is not None

    async def file_exists(key):
        return key in objects

    monkeypatch.setattr(enrichment, "get_parcel_by_reference", parcel_for_reference)
    monkeypatch.setattr(parcel_dossier, "gather_inputs", gather_inputs)
    monkeypatch.setattr(parcel_dossier, "build_dossier", build_dossier)
    monkeypatch.setattr(parcel_dossier, "render_dossier_pdf", render_pdf)
    monkeypatch.setattr(storage, "upload_file", upload_file)
    monkeypatch.setattr(storage, "download_file", download_file)
    monkeypatch.setattr(storage, "delete_file", delete_file)
    monkeypatch.setattr(storage, "file_exists", file_exists)
    return database, objects, calls


@pytest.mark.asyncio
async def test_archive_is_user_scoped_retry_safe_downloadable_and_deletable(monkeypatch):
    database, objects, calls = _wire_archive_backend(monkeypatch)
    from land_registry.routers.documents import DocumentGenerationRequest

    user_a = SimpleNamespace(id="owner-a")
    user_b = SimpleNamespace(id="owner-b")
    reference = "H501A048600.D"
    request = _request(f"/api/v1/documents/identita-particella/{reference}")
    body = DocumentGenerationRequest(inputs={})
    created = await document_router.generate_document(
        "identita-particella", reference, request, body,
        idempotency_header="reviewed-fixture", user=user_a,
    )
    retry = await document_router.generate_document(
        "identita-particella", reference, request, body,
        idempotency_header="reviewed-fixture", user=user_a,
    )
    document_id = created["id"]
    owner_list = await document_router.list_documents(reference, user_a)
    owner_pdf = await document_router.download_document(document_id, user_a)
    other_list = await document_router.list_documents(None, user_b)

    with pytest.raises(HTTPException) as other_pdf:
        await document_router.download_document(document_id, user_b)
    with pytest.raises(HTTPException) as other_delete:
        await document_router.delete_document(document_id, user_b)

    after_denied_access = await document_router.list_documents(None, user_a)
    deleted = await document_router.delete_document(document_id, user_a)
    after_delete = await document_router.list_documents(None, user_a)
    with pytest.raises(HTTPException) as missing_pdf:
        await document_router.download_document(document_id, user_a)

    assert created["id"] == retry["id"]
    assert created["report_id"] == retry["report_id"]
    assert created["snapshot"]["sections"] == [{
        "id": "cadastre",
        "title": "Cadastre",
        "figures": [{"label": "Parcel area", "value": "120 m²"}],
    }]
    assert len(owner_list["items"]) == 1
    assert calls == {"build": 1, "upload": 1}
    assert owner_pdf.body == b"%PDF-deterministic-fixture"
    assert other_list["items"] == []
    assert other_pdf.value.status_code == other_delete.value.status_code == 404
    assert len(after_denied_access["items"]) == 1
    assert deleted == {"success": True, "id": document_id}
    assert after_delete["items"] == []
    assert missing_pdf.value.status_code == 404
    assert objects == {}
    assert database.rows == {}


@pytest.mark.asyncio
async def test_disabled_archive_gate_generates_and_stores_nothing(monkeypatch):
    database, objects, calls = _wire_archive_backend(monkeypatch)
    monkeypatch.setattr(document_router, "DOCUMENT_ARCHIVE_ENABLED", False)

    with pytest.raises(HTTPException) as paused:
        await document_router.generate_document(
            "identita-particella",
            "H501A048600.D",
            _request("/api/v1/documents/identita-particella/H501A048600.D"),
            document_router.DocumentGenerationRequest(inputs={}),
            idempotency_header="gated",
            user=SimpleNamespace(id="owner-a"),
        )

    assert paused.value.status_code == 503
    assert calls == {"build": 0, "upload": 0}
    assert database.rows == {} and objects == {}


def test_document_snapshot_only_keeps_bounded_rendered_key_value_figures():
    snapshot = document_router._snapshot_document_sections({
        "sections": [
            {
                "id": "risks",
                "title": "Risks",
                "blocks": [
                    {"type": "kv", "rows": [["Flood zone", "P2"], ["Unavailable", None]]},
                    {"type": "note", "text": "Not a legal determination"},
                    {"type": "image", "file": "map.svg"},
                ],
            },
            {"id": "malformed", "blocks": [{"type": "kv", "rows": None}]},
        ]
    })

    assert snapshot == [{
        "id": "risks",
        "title": "Risks",
        "figures": [{"label": "Flood zone", "value": "P2"}],
    }]


@pytest.mark.asyncio
async def test_archive_storage_failure_does_not_publish_a_ready_entry(monkeypatch):
    database, _objects, _calls = _wire_archive_backend(monkeypatch, upload_failure=True)
    from land_registry.routers.documents import DocumentGenerationRequest

    user = SimpleNamespace(id="owner-a")
    with pytest.raises(HTTPException) as failed:
        await document_router.generate_document(
            "identita-particella",
            "H501A048600.D",
            _request("/api/v1/documents/identita-particella/H501A048600.D"),
            DocumentGenerationRequest(inputs={}),
            idempotency_header="storage-outage",
            user=user,
        )
    listed = await document_router.list_documents(None, user)

    assert failed.value.status_code == 503
    assert listed["items"] == []
    assert len(database.rows) == 1
    assert next(iter(database.rows.values()))["status"] == "failed"


class _PurgeDB:
    """Just enough of the connection API to run the real expiry purge."""

    def __init__(self, rows):
        self.rows = {row["id"]: row for row in rows}

    def get_connection(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def transaction(self):
        return self

    async def fetch(self, query, owner_id, limit):
        assert "expires_at <= CURRENT_TIMESTAMP" in query
        return [dict(row) for row in self.rows.values()][:limit]

    async def execute(self, query, *args):
        if "SET delete_requested = TRUE" in query:
            self.rows[args[0]]["delete_requested"] = True
        elif "DELETE FROM parcel_document_archives" in query:
            self.rows.pop(args[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_deletes", [True, False])
async def test_expiry_purge_removes_the_row_only_after_the_pdf_is_gone(monkeypatch, storage_deletes):
    from land_registry import database, parcel_retention, storage

    db = _PurgeDB([{"id": 1, "owner_user_id": "owner-a", "storage_key": "k", "canonical_document_id": None}])
    objects = {"k": b"%PDF"}

    async def delete_file(key):
        if storage_deletes:
            objects.pop(key)
        return storage_deletes

    async def file_exists(key):
        return key in objects

    monkeypatch.setattr(database, "get_async_db", lambda: db)
    monkeypatch.setattr(storage, "delete_file", delete_file)
    monkeypatch.setattr(storage, "file_exists", file_exists)

    result = await parcel_retention.purge_expired_document_archives()

    assert result == {"selected": 1, "deleted": int(storage_deletes), "failed": int(not storage_deletes)}
    if storage_deletes:
        assert db.rows == {} and objects == {}
    else:
        # Kept, marked for retry, and therefore hidden from downloads.
        assert db.rows[1]["delete_requested"] is True
