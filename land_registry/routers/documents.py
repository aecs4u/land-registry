"""Authenticated archive API for generated parcel documents."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from land_registry import parcel_dossier
from land_registry.documents.registry import (
    DOCUMENT_TYPES,
    get_document_type,
    missing_input_message,
    missing_inputs,
)
from land_registry.i18n import detect_locale
from land_registry.routers.auth import get_current_user

log = logging.getLogger(__name__)
router = APIRouter()

_RENDERER_VERSION = "parcel-documents-v1"
_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "documents" / "parcel_dossier.typ"
try:
    _TEMPLATE_VERSION = hashlib.sha256(_TEMPLATE_PATH.read_bytes()).hexdigest()[:20]
except OSError:
    _TEMPLATE_VERSION = "unknown"


class DocumentGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, Any] = Field(default_factory=dict)
    feature_id: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _archive_response(row: Any) -> dict[str, Any]:
    result = dict(row)
    for key in ("inputs", "snapshot", "dataset_versions"):
        value = result.get(key)
        if isinstance(value, str):
            try:
                result[key] = json.loads(value)
            except json.JSONDecodeError:
                result[key] = {}
    for key in ("created_at", "updated_at"):
        if isinstance(result.get(key), datetime):
            result[key] = result[key].astimezone(UTC).isoformat()
    result.pop("owner_user_id", None)
    result.pop("storage_key", None)
    result.pop("canonical_document_id", None)
    result.pop("idempotency_key", None)
    return result


def _db():
    from land_registry.routers.api import _saved_parcels_use_postgres
    from land_registry.database import get_async_db

    if not _saved_parcels_use_postgres():
        raise HTTPException(
            status_code=503,
            detail="Generated document archive requires the configured PostgreSQL document store",
        )
    return get_async_db()


def _localized(locale: str, english: str, italian: str) -> str:
    return english if locale.lower().startswith("en") else italian


async def _owned_archive_row(document_id: int, owner_user_id: str) -> Any:
    return await _db().fetchrow(
        "SELECT * FROM parcel_document_archives WHERE id = $1 AND owner_user_id = $2 AND status = 'ready'",
        document_id,
        owner_user_id,
    )


@router.get("/documents/types")
async def list_document_types(request: Request):
    """List registered reports and the inputs needed to build each one."""
    locale = detect_locale(request)
    return {"types": [item.as_dict(locale) for item in DOCUMENT_TYPES]}


@router.post(
    "/documents/{type}/{reference}",
    responses={401: {"description": "Authentication required"}, 404: {"description": "Unknown document or parcel"}, 422: {"description": "Missing or invalid inputs"}},
)
async def generate_document(
    type: str,
    reference: str,
    request: Request,
    body: DocumentGenerationRequest,
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
    user=Depends(get_current_user),
):
    locale = detect_locale(request)
    spec = get_document_type(type)
    if spec is None:
        raise HTTPException(status_code=404, detail=_localized(locale, "Unknown parcel document type", "Tipo di documento particella sconosciuto"))
    inputs = dict(body.inputs)
    missing = missing_inputs(type, inputs)
    if missing:
        raise HTTPException(status_code=422, detail=missing_input_message(type, missing, locale))
    if type == "stima-valore":
        try:
            inputs["surface_sqm"] = float(inputs["surface_sqm"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=missing_input_message(type, ["surface_sqm"], locale))
        if inputs["surface_sqm"] <= 0:
            raise HTTPException(status_code=422, detail=missing_input_message(type, ["surface_sqm"], locale))
        accessory_areas: dict[str, float] = {}
        for key in ("balcony_sqm", "terrace_sqm", "garden_sqm", "cellar_sqm", "attic_sqm"):
            if inputs.get(key) in (None, ""):
                continue
            try:
                area_value = float(inputs[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=_localized(locale, f"{key} must be a non-negative number", f"{key} deve essere un numero non negativo"))
            if not math.isfinite(area_value) or area_value < 0 or area_value > 100_000:
                raise HTTPException(status_code=422, detail=_localized(locale, f"{key} must be between 0 and 100000", f"{key} deve essere compreso tra 0 e 100000"))
            accessory_areas[key] = area_value
        recorded_only: dict[str, Any] = {}
        if inputs.get("floor") not in (None, ""):
            try:
                floor = float(inputs["floor"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=_localized(locale, "floor must be an integer", "Il piano deve essere un numero intero"))
            if not math.isfinite(floor) or not floor.is_integer() or floor < -20 or floor > 250:
                raise HTTPException(status_code=422, detail=_localized(locale, "floor must be an integer between -20 and 250", "Il piano deve essere un numero intero tra -20 e 250"))
            recorded_only["floor"] = int(floor)
        lift = inputs.get("lift")
        if lift not in (None, "", "yes", "no"):
            raise HTTPException(status_code=422, detail=_localized(locale, "lift must be yes or no", "L'ascensore deve essere indicato come sì o no"))
        if lift:
            recorded_only["lift"] = lift

    user_id = str(getattr(user, "id", "") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail=_localized(locale, "Authentication required", "Autenticazione richiesta"))
    normalised_inputs = json.dumps(_jsonable(inputs), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    idempotency_key = (
        (idempotency_header or body.idempotency_key or "").strip()
        or hashlib.sha256(f"{user_id}|{type}|{reference}|{normalised_inputs}".encode()).hexdigest()
    )
    report_id = parcel_dossier.new_report_id()
    db = _db()
    reservation = await db.fetchrow(
        """
        INSERT INTO parcel_document_archives
            (owner_user_id, parcel_reference, document_type, title, inputs,
             report_id, renderer_version, template_version, status, idempotency_key)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, 'pending', $9)
        ON CONFLICT (owner_user_id, idempotency_key) DO NOTHING
        RETURNING *
        """,
        user_id,
        reference,
        type,
        spec.title_en if locale == "en" else spec.title_it,
        json.dumps(_jsonable(inputs)),
        report_id,
        _RENDERER_VERSION,
        _TEMPLATE_VERSION,
        idempotency_key,
    )
    if reservation is None:
        reservation = await db.fetchrow(
            "SELECT * FROM parcel_document_archives WHERE owner_user_id = $1 AND idempotency_key = $2",
            user_id,
            idempotency_key,
        )
        stored_inputs = reservation.get("inputs") if reservation else None
        if isinstance(stored_inputs, str):
            try:
                stored_inputs = json.loads(stored_inputs)
            except json.JSONDecodeError:
                stored_inputs = None
        same_request = bool(
            reservation
            and reservation.get("parcel_reference") == reference
            and reservation.get("document_type") == type
            and stored_inputs == _jsonable(inputs)
        )
        if reservation and reservation["status"] == "ready" and same_request:
            return _archive_response(reservation)
        if reservation and reservation["status"] == "failed" and same_request:
            reservation = await db.fetchrow(
                """UPDATE parcel_document_archives
                   SET report_id = $1, status = 'pending', canonical_document_id = NULL,
                       snapshot = '{}'::jsonb, dataset_versions = '{}'::jsonb,
                       content_sha256 = NULL, storage_key = NULL, size_bytes = NULL,
                       renderer_version = $2, template_version = $3,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = $4 AND owner_user_id = $5 AND status = 'failed'
                   RETURNING *""",
                report_id,
                _RENDERER_VERSION,
                _TEMPLATE_VERSION,
                int(reservation["id"]),
                user_id,
            )
        else:
            raise HTTPException(status_code=409, detail=_localized(locale, "This document request is already being processed or the idempotency key was reused", "Questa richiesta è già in elaborazione oppure la chiave di idempotenza è già stata usata per altri dati"))
        if reservation is None:
            raise HTTPException(status_code=409, detail=_localized(locale, "This document request is already being processed", "Questa richiesta è già in elaborazione"))

    storage_key: str | None = None
    try:
        from land_registry.routers import enrichment
        from land_registry.storage import upload_file

        parcel = await enrichment.get_parcel_by_reference(reference, id=body.feature_id)
        with parcel_dossier.collect_source_timings():
            if type == "fotovoltaico":
                gathered = await parcel_dossier.gather_inputs(reference, parcel, include_rooftop_pv=True)
            else:
                gathered = await parcel_dossier.gather_inputs(reference, parcel)
        if type == "stima-valore":
            quote_rows = ((gathered.get("omi_quotes") or {}).get("quotes") or [])
            requested_type = str(inputs.get("property_type") or "").strip().casefold()
            requested_zone = str(inputs.get("zone") or "").strip().casefold()
            requested_state = str(inputs.get("conservation_state") or "").strip().casefold()
            matching_quotes = [
                quote for quote in quote_rows
                if str(quote.get("cod_tipologia") or "").strip().casefold() == requested_type
                and str(quote.get("zona") or "").strip().casefold() == requested_zone
                and str(quote.get("stato_conservazione") or "").strip().casefold() == requested_state
            ]
            if len(matching_quotes) != 1:
                raise HTTPException(status_code=422, detail=_localized(locale, "The confirmed OMI quote does not match one unique published zone, type and condition row", "La quotazione OMI confermata non corrisponde a una sola riga pubblicata per zona, tipologia e stato"))
            quote = matching_quotes[0]
            surface = float(inputs["surface_sqm"])
            sale_min = float(quote["prezzo_min"]) * surface
            sale_max = float(quote["prezzo_max"]) * surface
            rent_min_raw = quote.get("locazione_min")
            rent_max_raw = quote.get("locazione_max")
            annual_rent = None if rent_min_raw is None or rent_max_raw is None else {
                "min_eur": float(rent_min_raw) * surface * 12,
                "max_eur": float(rent_max_raw) * surface * 12,
            }
            gathered["confirmed_valuation"] = {
                "surface_sqm": surface,
                "surface_basis": inputs["surface_basis"],
                "property_type": inputs["property_type"],
                "zone": quote.get("zona"),
                "conservation_state": quote.get("stato_conservazione"),
                "sale_min_eur": sale_min,
                "sale_max_eur": sale_max,
                "annual_rent": annual_rent,
                "rent_source_min_eur_sqm_month": rent_min_raw,
                "rent_source_max_eur_sqm_month": rent_max_raw,
                "accessory_areas_sqm": accessory_areas,
                "recorded_only": recorded_only,
                "confirmed": True,
            }
            gathered["selected_omi_quote"] = quote
        if type == "fotovoltaico":
            rooftop = gathered.get("building_rooftop") or {}
            rooftop_data = rooftop.get("data") if isinstance(rooftop.get("data"), dict) else {}
            buildings = rooftop_data.get("buildings") or []
            requested_building = str(inputs.get("building_id") or "")
            matching_buildings = [
                item for item in buildings
                if str(item.get("building_id") or item.get("id") or "") == requested_building
            ]
            if len(matching_buildings) != 1 or matching_buildings[0].get("available") is not True:
                raise HTTPException(status_code=422, detail=_localized(locale, "The selected OSM building has no available rooftop PV screening", "Lo screening fotovoltaico della copertura selezionata non è disponibile"))
            gathered["building_rooftop"] = {
                **rooftop,
                "data": {**rooftop_data, "buildings": matching_buildings},
            }
        gathered["document_inputs"] = inputs
        gathered["document_type"] = type
        variables, files = parcel_dossier.build_dossier(
            gathered,
            locale=locale,
            report_id=report_id,
            page_url=parcel_dossier.map_url(str(request.base_url), reference),
            document_type=type,
        )
        pdf = await parcel_dossier.render_dossier_pdf(variables, files)
        digest = hashlib.sha256(pdf).hexdigest()
        owner_folder = hashlib.sha256(user_id.encode()).hexdigest()[:24]
        stored = await upload_file(
            pdf,
            f"{report_id}.pdf",
            content_type="application/pdf",
            folder=f"parcel-documents/{owner_folder}",
            metadata={"report_id": report_id, "sha256": digest, "document_type": type},
        )
        if getattr(stored, "success", True) is False:
            raise RuntimeError("Storage adapter rejected the PDF")
        storage_key = (
            getattr(stored, "key", None)
            or getattr(stored, "storage_key", None)
            or getattr(getattr(stored, "file", None), "key", None)
            or getattr(getattr(stored, "file", None), "path", None)
        )
        if not storage_key:
            raise RuntimeError("Storage adapter did not return a file key")

        canonical_id = uuid4()
        version_id = uuid4()
        now = datetime.now(UTC)
        versions = {
            key: value
            for key, value in gathered.items()
            if key not in {"parcel", "neighbours"} and isinstance(value, dict)
        }
        dataset_versions = {
            key: value.get("dataset_version") or value.get("data_vintage")
            for key, value in versions.items()
            if value.get("dataset_version") or value.get("data_vintage")
        }
        props = (parcel.get("properties") or {}) if isinstance(parcel, dict) else {}
        snapshot = {
            "area_sqm": props.get("computed_area_sqm") or props.get("area_sqm"),
            "municipality": props.get("municipality_name") or props.get("municipality"),
            "reference": reference,
            "source_release": props.get("source_release"),
            "confirmed_valuation": gathered.get("confirmed_valuation"),
        }
        async with db.get_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO canonical_documents
                       (id, source_system, document_type, title, created_at, updated_at)
                       VALUES ($1, 'land_registry', 'parcel_report', $2, $3, $3)""",
                    canonical_id,
                    spec.title_en if locale == "en" else spec.title_it,
                    now,
                )
                await conn.execute(
                    """INSERT INTO canonical_document_versions
                       (id, document_id, version_number, content_hash, retrieved_at,
                        mime_type, raw_payload, created_at, updated_at)
                       VALUES ($1, $2, 1, $3, $4, 'application/pdf', $5::jsonb, $4, $4)""",
                    version_id,
                    canonical_id,
                    digest,
                    now,
                    json.dumps({
                        "report_id": report_id,
                        "renderer_version": _RENDERER_VERSION,
                        "template_version": _TEMPLATE_VERSION,
                        "dataset_versions": dataset_versions,
                        "validated_inputs": _jsonable(inputs),
                        "confirmed_valuation": _jsonable(gathered.get("confirmed_valuation")),
                    }),
                )
                try:
                    parcel_row = await conn.fetchrow(
                        """SELECT id FROM canonical_cadastral_parcels
                           WHERE national_reference = $1
                           ORDER BY created_at DESC LIMIT 1""",
                        reference,
                    )
                    if parcel_row is not None:
                        await conn.execute(
                            """INSERT INTO canonical_document_links
                               (id, document_id, entity_type, entity_id, relation_type, created_at, updated_at)
                               VALUES ($1, $2, 'parcel', $3, 'generated_report', $4, $4)""",
                            uuid4(), canonical_id, parcel_row["id"], now,
                        )
                except Exception:
                    # The app archive still owns the stable parcel reference;
                    # some canonical imports may not yet include this parcel.
                    log.info("Canonical parcel link not created for generated report %s", report_id)
                row = await conn.fetchrow(
                    """UPDATE parcel_document_archives
                       SET canonical_document_id = $1, snapshot = $2::jsonb,
                           dataset_versions = $3::jsonb, content_sha256 = $4,
                           storage_key = $5, size_bytes = $6, status = 'ready',
                           updated_at = CURRENT_TIMESTAMP
                       WHERE id = $7 AND owner_user_id = $8
                       RETURNING *""",
                    canonical_id,
                    json.dumps(_jsonable(snapshot)),
                    json.dumps(_jsonable(dataset_versions)),
                    digest,
                    str(storage_key),
                    len(pdf),
                    int(reservation["id"]),
                    user_id,
                )
        return _archive_response(row)
    except HTTPException:
        await db.execute(
            "UPDATE parcel_document_archives SET status = 'failed', updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND owner_user_id = $2",
            int(reservation["id"]), user_id,
        )
        raise
    except Exception as exc:  # noqa: BLE001 - keep provider/storage detail out of API responses
        if storage_key:
            try:
                from land_registry.storage import delete_file

                await delete_file(storage_key)
            except Exception:
                log.warning("Could not clean up failed parcel document object", exc_info=True)
        await db.execute(
            "UPDATE parcel_document_archives SET status = 'failed', updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND owner_user_id = $2",
            int(reservation["id"]), user_id,
        )
        log.warning("Parcel document generation failed for %s (%s)", reference, exc.__class__.__name__)
        raise HTTPException(status_code=503, detail=_localized(locale, "The parcel document could not be generated", "Non è stato possibile generare il documento della particella")) from exc


@router.get("/documents", responses={401: {"description": "Authentication required"}})
async def list_documents(
    parcel_reference: str | None = Query(default=None, max_length=512),
    user=Depends(get_current_user),
):
    user_id = str(user.id)
    db = _db()
    rows = await db.fetch(
        """SELECT * FROM parcel_document_archives
           WHERE owner_user_id = $1 AND status = 'ready'
             AND ($2::text IS NULL OR parcel_reference = $2)
           ORDER BY created_at DESC, id DESC LIMIT 200""",
        user_id,
        parcel_reference,
    )
    return {"items": [_archive_response(row) for row in rows]}


@router.get("/documents/{id}/pdf", responses={401: {"description": "Authentication required"}, 404: {"description": "Document not found"}})
async def download_document(id: int, user=Depends(get_current_user)):
    row = await _owned_archive_row(id, str(user.id))
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        from land_registry.storage import download_file

        content = await download_file(str(row["storage_key"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("Archived parcel PDF is unavailable: %s", id, exc_info=True)
        raise HTTPException(status_code=503, detail="The archived PDF is temporarily unavailable") from exc
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", str(row["report_id"])) + ".pdf"
    return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.delete("/documents/{id}", responses={401: {"description": "Authentication required"}, 404: {"description": "Document not found"}})
async def delete_document(id: int, user=Depends(get_current_user)):
    db = _db()
    row = await _owned_archive_row(id, str(user.id))
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    from land_registry.storage import delete_file

    try:
        await delete_file(str(row["storage_key"]))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="The archived PDF could not be deleted") from exc
    canonical_id = row["canonical_document_id"]
    async with db.get_connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM parcel_document_archives WHERE id = $1 AND owner_user_id = $2", id, str(user.id))
            if canonical_id:
                await conn.execute("DELETE FROM canonical_document_links WHERE document_id = $1", canonical_id)
                await conn.execute("DELETE FROM canonical_document_versions WHERE document_id = $1", canonical_id)
                await conn.execute("DELETE FROM canonical_documents WHERE id = $1", canonical_id)
    return {"success": True, "id": id}


__all__ = ["DocumentGenerationRequest", "router"]
