"""Opt-in matching and persistence for saved-parcel hazard alerts.

Run the scheduled matcher with ``python -m land_registry.parcel_alerts``.
The source event identity plus severity is unique, so repeated feed snapshots
are ignored while a material severity change can create a new notification.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Iterable
from urllib.parse import quote

from aecs4u_domain.opendata.models.notification import NotificationPriority, NotificationType

log = logging.getLogger(__name__)


def _event_key(item: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(item.get("saved_parcel_id") or ""),
        str(item.get("source") or "").lower(),
        str(item.get("source_event_id") or ""),
        str(item.get("severity") or "").lower(),
    )


def _qualifying(candidate: dict[str, Any]) -> bool:
    source = str(candidate.get("source") or "").lower()
    severity = str(candidate.get("severity") or "").lower()
    if source in {"dpc", "dpc_criticality", "bulletin"}:
        return severity in {"orange", "red"}
    if source in {"firms", "firms_fire", "fire"}:
        return severity in {"fire", "high", "active"}
    return False


def evaluate_alert_candidates(
    saved_parcels: Iterable[dict[str, Any]],
    candidates: Iterable[dict[str, Any]],
    previous_keys: Iterable[dict[str, Any] | tuple[str, str, str, str]] = (),
) -> dict[str, Any]:
    """Apply opt-in, freshness and per-severity event de-duplication rules."""
    saved = {str(item.get("id")): item for item in saved_parcels}
    previous = set()
    for item in previous_keys:
        previous.add(item if isinstance(item, tuple) else _event_key(item))

    source_status = {"dpc": "unknown", "firms": "unknown"}
    notifications: list[dict[str, Any]] = []
    seen = set(previous)
    for raw in candidates:
        candidate = dict(raw)
        source = str(candidate.get("source") or "").lower()
        source_family = "firms" if source in {"firms", "firms_fire", "fire"} else "dpc"
        coverage = str(candidate.get("source_coverage") or "").lower()
        if coverage in {"partial", "incomplete"}:
            source_status[source_family] = "partial"
            continue
        fresh = candidate.get("source_fresh") is True
        if not fresh:
            source_status[source_family] = "stale"
            continue
        if source_status[source_family] == "unknown":
            source_status[source_family] = "current"
        parcel = saved.get(str(candidate.get("saved_parcel_id")))
        if not parcel or parcel.get("hazard_alerts_opt_in") is not True or not _qualifying(candidate):
            continue
        event_id = str(candidate.get("source_event_id") or "").strip()
        if not event_id:
            continue
        candidate["source"] = source_family
        key = _event_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        candidate["owner_user_id"] = str(parcel.get("user_id") or "")
        candidate["parcel_reference"] = str(parcel.get("national_reference") or "")
        notifications.append(candidate)

    return {"notifications": notifications, "source_status": source_status, "no_hazard": None}


async def _saved_parcels_with_opt_in() -> list[dict[str, Any]]:
    from land_registry.routers.api import _saved_parcels_use_postgres
    from land_registry.database import get_async_db

    if not _saved_parcels_use_postgres():
        raise RuntimeError("Scheduled parcel alerts require the configured PostgreSQL store")
    rows = await get_async_db().fetch(
        """SELECT id, user_id, national_reference, geometry, hazard_alerts_opt_in
           FROM saved_parcels
           WHERE hazard_alerts_opt_in IS TRUE AND geometry IS NOT NULL
             AND national_reference IS NOT NULL"""
    )
    return [dict(row) for row in rows]


async def _candidates_for_parcel(parcel: dict[str, Any]) -> list[dict[str, Any]]:
    from land_registry.routers.api import _saved_parcel_active_hazards

    hazards = await _saved_parcel_active_hazards(parcel)
    candidates = []
    for hazard in hazards:
        source = "dpc" if hazard.get("type") == "dpc_criticality" else "firms"
        observed_at = hazard.get("issue_time") or hazard.get("observed_at")
        candidates.append({
            "saved_parcel_id": parcel["id"],
            "source": source,
            "source_event_id": hazard.get("source_event_id"),
            "severity": hazard.get("severity") or ("fire" if source == "firms" else "unknown"),
            "observed_at": observed_at,
            "source_fresh": hazard.get("source_fresh") is True,
            "source_coverage": hazard.get("source_coverage") or hazard.get("coverage_status"),
            "source_record_url": hazard.get("source_record_url"),
            "source_label": hazard.get("label"),
            "distance_km": hazard.get("distance_km"),
            "source_name": hazard.get("source"),
        })
    return candidates


async def _persist_notifications(items: list[dict[str, Any]]) -> int:
    from land_registry.database import get_async_db

    db = get_async_db()
    created = 0
    for item in items:
        try:
            observed = item.get("observed_at")
            try:
                observed_at = datetime.fromisoformat(str(observed).replace("Z", "+00:00")) if observed else None
            except ValueError:
                observed_at = None
            reference = str(item.get("parcel_reference") or "")
            source = str(item.get("source") or "")
            severity = str(item.get("severity") or "")
            event_id = str(item.get("source_event_id") or "")
            title = (
                "Fire detection near saved parcel" if source == "firms"
                else f"{severity.title()} DPC criticality zone near saved parcel"
            )[:200]
            parts = [f"{item.get('source_label') or item.get('source_name') or source}."]
            if observed:
                parts.append(f"Observed: {observed}.")
            if item.get("distance_km") is not None:
                parts.append(f"Nearest detection: {item['distance_km']} km from the parcel boundary.")
            message = " ".join(parts)[:1000]
            extra_data = {
                "kind": "parcel_hazard_alert",
                "parcel_reference": reference,
                "saved_parcel_id": item.get("saved_parcel_id"),
                "source": source,
                "source_name": item.get("source_name"),
                "source_event_id": event_id,
                "source_record_url": item.get("source_record_url"),
                "severity": severity,
                "observed_at": observed,
                "distance_km": item.get("distance_km"),
            }
            async with db.get_connection() as conn:
                async with conn.transaction():
                    event = await conn.fetchrow(
                        """INSERT INTO parcel_hazard_alert_events
                           (owner_user_id, saved_parcel_id, parcel_reference, source,
                            source_event_id, severity, observed_at, payload)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                           ON CONFLICT (saved_parcel_id, source, source_event_id, severity) DO NOTHING
                           RETURNING id""",
                        item["owner_user_id"],
                        int(item["saved_parcel_id"]),
                        reference,
                        source,
                        event_id,
                        severity,
                        observed_at,
                        json.dumps(extra_data),
                    )
                    if event is None:
                        continue
                    notification = await conn.fetchrow(
                        """INSERT INTO notifications
                           (user_id, title, message, notification_type, priority,
                            action_url, action_label, extra_data, is_read, is_archived, created_at)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8::json, FALSE, FALSE, CURRENT_TIMESTAMP)
                           RETURNING id""",
                        item["owner_user_id"],
                        title,
                        message,
                        NotificationType.SYSTEM.value,
                        (NotificationPriority.HIGH if severity in {"red", "orange"} else NotificationPriority.MEDIUM).value,
                        f"/map?parcel={quote(reference, safe='')}",
                        "Open parcel",
                        json.dumps(extra_data),
                    )
                    await conn.execute(
                        "UPDATE parcel_hazard_alert_events SET notification_id = $1 WHERE id = $2",
                        notification["id"],
                        event["id"],
                    )
            created += 1
        except Exception:
            log.exception("Could not persist parcel hazard alert for saved parcel %s", item.get("saved_parcel_id"))
    return created


async def process_saved_parcel_alerts() -> dict[str, Any]:
    """Match current DPC/FIRMS source observations to opted-in saved parcels."""
    from land_registry.database import get_async_db

    saved = await _saved_parcels_with_opt_in()
    if not saved:
        return {"saved_parcels": 0, "created": 0, "source_status": {"dpc": "unknown", "firms": "unknown"}}
    ids = [int(item["id"]) for item in saved]
    previous_rows = await get_async_db().fetch(
        """SELECT saved_parcel_id, source, source_event_id, severity
           FROM parcel_hazard_alert_events WHERE saved_parcel_id = ANY($1::bigint[])""",
        ids,
    )
    candidates = []
    for parcel in saved:
        try:
            items = await _candidates_for_parcel(parcel)
        except Exception:
            log.exception("Hazard lookup failed for saved parcel %s", parcel.get("id"))
            continue
        candidates.extend(items)
    evaluated = evaluate_alert_candidates(saved, candidates, [dict(item) for item in previous_rows])
    created = await _persist_notifications(evaluated["notifications"])
    return {
        "saved_parcels": len(saved),
        "candidates": len(candidates),
        "created": created,
        "source_status": evaluated["source_status"],
    }


async def _run() -> None:
    from land_registry.database import close_database, init_database

    await init_database()
    try:
        result = await process_saved_parcel_alerts()
        log.info("Saved-parcel alert run complete: %s", result)
    finally:
        await close_database()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


__all__ = ["evaluate_alert_candidates", "process_saved_parcel_alerts"]
