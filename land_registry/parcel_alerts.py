"""Opt-in matching and persistence for saved-parcel hazard alerts.

Run the scheduled matcher with ``python -m land_registry.parcel_alerts``.
The source event identity plus severity is unique, so repeated feed snapshots
are ignored while a material severity change can create a new notification.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Iterable
from urllib.parse import quote

from aecs4u_domain.opendata.models.notification import NotificationPriority, NotificationType
from land_registry.parcel_feature_gates import PARCEL_ALERTS_ENABLED

log = logging.getLogger(__name__)
_JOB_NAME = "saved_parcel_hazard_alerts"
_PARCEL_BATCH_SIZE = 50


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


def _feed_state(candidate: dict[str, Any]) -> dict[str, Any]:
    coverage = str(candidate.get("source_coverage") or "").strip().lower()
    partial = coverage in {"partial", "incomplete"}
    freshness = (
        "current" if candidate.get("source_fresh") is True
        else "stale" if candidate.get("source_fresh") is False
        else "unknown"
    )
    if partial and freshness == "stale":
        status = "partial_stale"
    elif partial:
        status = "partial"
    elif freshness == "stale":
        status = "stale"
    elif freshness == "current":
        status = "current_coverage_unknown" if coverage not in {"full", "complete", "covered"} else "current"
    else:
        status = "unknown"
    return {
        "status": status,
        "freshness": freshness,
        "coverage": "partial" if partial else (coverage or "unknown"),
        "observed_at": candidate.get("observed_at"),
    }


def _empty_parcel_feed_state() -> dict[str, Any]:
    return {
        "dpc": {"status": "unknown", "freshness": "unknown", "coverage": "unknown"},
        "firms": {"status": "unknown", "freshness": "unknown", "coverage": "unknown"},
    }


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
    parcel_status = {
        str(item.get("id")): _empty_parcel_feed_state()
        for item in saved.values()
    }
    notifications: list[dict[str, Any]] = []
    source_complete: dict[str, set[str]] = {"dpc": set(), "firms": set()}
    active_event_keys: set[tuple[str, str, str, str]] = set()
    seen = set(previous)
    for raw in candidates:
        candidate = dict(raw)
        source = str(candidate.get("source") or "").lower()
        source_family = "firms" if source in {"firms", "firms_fire", "fire"} else "dpc"
        parcel_id = str(candidate.get("saved_parcel_id") or "")
        feed_state = _feed_state(candidate)
        if parcel_id in parcel_status:
            prior_state = parcel_status[parcel_id][source_family]
            if prior_state.get("status") in {"unknown", "current"} or feed_state["status"] in {"stale", "partial", "partial_stale"}:
                parcel_status[parcel_id][source_family] = feed_state
        coverage = str(candidate.get("source_coverage") or "").lower()
        partial_coverage = coverage in {"partial", "incomplete"}
        fresh = candidate.get("source_fresh")
        if (
            candidate.get("source_status_only") is True
            and fresh is True
            and coverage in {"full", "complete", "covered"}
        ):
            source_complete[source_family].add(parcel_id)
        if fresh is None:
            if source_status[source_family] == "unknown" and partial_coverage:
                source_status[source_family] = "partial"
            continue
        if fresh is False:
            source_status[source_family] = "partial_stale" if partial_coverage else "stale"
            continue
        if source_status[source_family] == "unknown":
            source_status[source_family] = "partial" if partial_coverage else "current"
        parcel = saved.get(str(candidate.get("saved_parcel_id")))
        if not parcel or parcel.get("hazard_alerts_opt_in") is not True or not _qualifying(candidate):
            continue
        event_id = str(candidate.get("source_event_id") or "").strip()
        if not event_id:
            continue
        candidate["source"] = source_family
        key = _event_key(candidate)
        active_event_keys.add(key)
        if key in seen:
            continue
        seen.add(key)
        candidate["owner_user_id"] = str(parcel.get("user_id") or "")
        candidate["parcel_reference"] = str(parcel.get("national_reference") or "")
        notifications.append(candidate)

    return {
        "notifications": notifications,
        "source_status": source_status,
        "parcel_status": parcel_status,
        "source_complete": source_complete,
        "active_event_keys": active_event_keys,
        # A feed without a matched, fresh and complete event is not evidence
        # that the parcel has no hazard.
        "no_hazard": None,
    }


async def _saved_parcels_with_opt_in() -> list[dict[str, Any]]:
    from land_registry.routers.api import _saved_parcels_use_postgres
    from land_registry.database import get_async_db

    if not _saved_parcels_use_postgres():
        raise RuntimeError("Scheduled parcel alerts require the configured PostgreSQL store")
    rows = await get_async_db().fetch(
        """SELECT id, user_id, national_reference, geometry, hazard_alerts_opt_in
           FROM saved_parcels
           WHERE hazard_alerts_opt_in IS TRUE AND geometry IS NOT NULL
             AND national_reference IS NOT NULL
           ORDER BY id"""
    )
    return [dict(row) for row in rows]


async def _load_job_checkpoint(db: Any) -> int:
    row = await db.fetchrow(
        """INSERT INTO parcel_alert_job_state (job_name)
           VALUES ($1) ON CONFLICT (job_name) DO NOTHING
           RETURNING last_saved_parcel_id""",
        _JOB_NAME,
    )
    if row is None:
        row = await db.fetchrow(
            "SELECT last_saved_parcel_id FROM parcel_alert_job_state WHERE job_name = $1",
            _JOB_NAME,
        )
    return max(0, int((row or {}).get("last_saved_parcel_id") or 0))


async def _save_job_state(
    db: Any,
    *,
    checkpoint: int,
    status: str,
    started_at: datetime,
    completed_at: datetime | None,
    result: dict[str, Any],
) -> None:
    await db.execute(
        """INSERT INTO parcel_alert_job_state
             (job_name, last_saved_parcel_id, run_started_at, run_completed_at,
              last_status, last_result, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6::jsonb, CURRENT_TIMESTAMP)
           ON CONFLICT (job_name) DO UPDATE SET
             last_saved_parcel_id = EXCLUDED.last_saved_parcel_id,
             run_started_at = EXCLUDED.run_started_at,
             run_completed_at = EXCLUDED.run_completed_at,
             last_status = EXCLUDED.last_status,
             last_result = EXCLUDED.last_result,
             updated_at = CURRENT_TIMESTAMP""",
        _JOB_NAME,
        max(0, int(checkpoint)),
        started_at,
        completed_at,
        status,
        json.dumps(result),
    )


def _merge_source_status(current: str, incoming: str) -> str:
    # Report the least trustworthy observed state across processed parcels.
    rank = {
        "current": 0,
        "current_coverage_unknown": 1,
        "unknown": 2,
        "partial": 3,
        "stale": 4,
        "partial_stale": 5,
        "unavailable": 6,
    }
    return incoming if rank.get(incoming, 2) > rank.get(current, 2) else current


async def _candidates_for_parcel(
    parcel: dict[str, Any], bulletin: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    from land_registry.routers.api import _saved_parcel_active_hazards

    hazards = await _saved_parcel_active_hazards(
        parcel, bulletin=bulletin, include_all_fires=True, include_source_status=True
    )
    candidates = []
    for hazard in hazards:
        source = "dpc" if hazard.get("source") == "dpc" or hazard.get("type") == "dpc_criticality" else "firms"
        observed_at = hazard.get("issue_time") or hazard.get("observed_at")
        candidates.append({
            "saved_parcel_id": parcel["id"],
            "source": source,
            "source_event_id": hazard.get("source_event_id"),
            "severity": hazard.get("severity") or ("fire" if source == "firms" else "unknown"),
            "observed_at": observed_at,
            "source_fresh": (
                hazard.get("source_fresh")
                if isinstance(hazard.get("source_fresh"), bool) else None
            ),
            "source_coverage": hazard.get("source_coverage") or hazard.get("coverage_status"),
            "source_record_url": hazard.get("source_record_url"),
            "coordinates": hazard.get("coordinates"),
            "source_label": hazard.get("label"),
            "distance_km": hazard.get("distance_km"),
            "source_name": hazard.get("source"),
            "source_status_only": hazard.get("source_status_only") is True,
        })
    return candidates


async def _persist_notifications(items: list[dict[str, Any]]) -> dict[str, int]:
    from land_registry.database import get_async_db

    db = get_async_db()
    created = 0
    deduplicated = 0
    failed = 0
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
            coordinates = item.get("coordinates")
            if isinstance(coordinates, dict):
                latitude = coordinates.get("latitude")
                longitude = coordinates.get("longitude")
                if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float)):
                    parts.append(f"Detection coordinates: {latitude:.5f}, {longitude:.5f}.")
            message = " ".join(parts)[:1000]
            extra_data = {
                "kind": "parcel_hazard_alert",
                "parcel_reference": reference,
                "saved_parcel_id": item.get("saved_parcel_id"),
                "source": source,
                "source_name": item.get("source_name"),
                "source_event_id": event_id,
                "source_record_url": item.get("source_record_url"),
                "coordinates": item.get("coordinates"),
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
                        old_event = await conn.fetchrow(
                            """SELECT status, resolution_source, notification_id
                               FROM parcel_hazard_alert_events
                               WHERE saved_parcel_id = $1 AND source = $2
                                 AND source_event_id = $3 AND severity = $4
                               FOR UPDATE""",
                            int(item["saved_parcel_id"]), source, event_id, severity,
                        )
                        if old_event and old_event.get("resolution_source") == "user":
                            await conn.execute(
                                """UPDATE parcel_hazard_alert_events
                                   SET last_seen_at = CURRENT_TIMESTAMP
                                   WHERE saved_parcel_id = $1 AND source = $2
                                     AND source_event_id = $3 AND severity = $4""",
                                int(item["saved_parcel_id"]), source, event_id, severity,
                            )
                            deduplicated += 1
                            continue
                        if old_event and old_event.get("notification_id") is not None:
                            await conn.execute("DELETE FROM notifications WHERE id = $1", old_event["notification_id"])
                        event = await conn.fetchrow(
                            """UPDATE parcel_hazard_alert_events
                               SET status = 'active', resolved_at = NULL,
                                   resolution_source = NULL,
                                   last_seen_at = CURRENT_TIMESTAMP, notification_id = NULL
                               WHERE saved_parcel_id = $1 AND source = $2
                                 AND source_event_id = $3 AND severity = $4
                                 AND status = 'resolved'
                               RETURNING id""",
                            int(item["saved_parcel_id"]), source, event_id, severity,
                        )
                        if event is None:
                            await conn.execute(
                                """UPDATE parcel_hazard_alert_events
                                   SET last_seen_at = CURRENT_TIMESTAMP
                                   WHERE saved_parcel_id = $1 AND source = $2
                                     AND source_event_id = $3 AND severity = $4
                                     AND status = 'active'""",
                                int(item["saved_parcel_id"]), source, event_id, severity,
                            )
                            deduplicated += 1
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
            failed += 1
            log.exception("Could not persist a saved-parcel hazard alert")
    return {"attempted": len(items), "created": created, "deduplicated": deduplicated, "failed": failed}


async def _persist_source_status(statuses: dict[str, dict[str, Any]]) -> int:
    """Store the latest per-parcel feed state; unknown is never a clear result."""
    from land_registry.database import get_async_db

    db = get_async_db()
    checked_at = datetime.now(UTC).isoformat()
    saved = 0
    for parcel_id, state in statuses.items():
        payload = {"checked_at": checked_at, "sources": state, "no_hazard": None}
        try:
            result = await db.fetchrow(
                """UPDATE saved_parcels SET hazard_alert_status = $1::jsonb
                   WHERE id = $2 AND hazard_alerts_opt_in IS TRUE
                   RETURNING id""",
                json.dumps(payload),
                int(parcel_id),
            )
            if result is not None:
                saved += 1
        except Exception:
            log.exception("Could not store saved-parcel alert-feed status")
    return saved


async def _update_event_lifecycle(
    previous_rows: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    source_complete: dict[str, set[str]],
) -> dict[str, int]:
    """Refresh active sightings and resolve only under fresh complete coverage."""
    from land_registry.database import get_async_db

    current: set[tuple[str, str, str, str]] = set()
    for candidate in candidates:
        if not _qualifying(candidate) or candidate.get("source_fresh") is not True:
            continue
        source = str(candidate.get("source") or "").lower()
        if source in {"firms_fire", "fire"}:
            candidate["source"] = "firms"
        elif source in {"dpc_criticality", "bulletin"}:
            candidate["source"] = "dpc"
        current.add(_event_key(candidate))

    db = get_async_db()
    updated = 0
    resolved = 0
    async with db.get_connection() as conn:
        async with conn.transaction():
            for row in previous_rows:
                key = _event_key(row)
                saved_parcel_id, source, _, _ = key
                if saved_parcel_id not in source_complete.get(source, set()):
                    continue
                if key in current:
                    result = await conn.execute(
                        """UPDATE parcel_hazard_alert_events
                           SET last_seen_at = CURRENT_TIMESTAMP
                           WHERE saved_parcel_id = $1 AND source = $2
                             AND source_event_id = $3 AND severity = $4
                             AND status = 'active'""",
                        int(saved_parcel_id), source, key[2], key[3],
                    )
                    updated += int(str(result).split()[-1])
                else:
                    result = await conn.execute(
                        """UPDATE parcel_hazard_alert_events
                           SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP,
                               resolution_source = 'source'
                           WHERE saved_parcel_id = $1 AND source = $2
                             AND source_event_id = $3 AND severity = $4
                             AND status = 'active'""",
                        int(saved_parcel_id), source, key[2], key[3],
                    )
                    resolved += int(str(result).split()[-1])
    return {"updated": updated, "resolved": resolved}


def _job_result(started_at: datetime, started_clock: float, **result: Any) -> dict[str, Any]:
    completed_at = datetime.now(UTC)
    return {
        **result,
        "run_started_at": started_at.isoformat(),
        "run_completed_at": completed_at.isoformat(),
        "duration_seconds": round(time.perf_counter() - started_clock, 3),
    }


async def process_saved_parcel_alerts() -> dict[str, Any]:
    """Match current DPC/FIRMS source observations to opted-in saved parcels."""
    if not PARCEL_ALERTS_ENABLED:
        started_at = datetime.now(UTC)
        started_clock = time.perf_counter()
        return _job_result(
            started_at,
            started_clock,
            status="disabled",
            reason="backup_restore_lifecycle_unverified",
            saved_parcels=0,
            parcels_processed=0,
            batches=0,
            candidates=0,
            status_rows_updated=0,
            status_write_failures=0,
            notifications_attempted=0,
            notifications_created=0,
        )
    from land_registry.database import get_async_db

    started_at = datetime.now(UTC)
    started_clock = time.perf_counter()
    saved = await _saved_parcels_with_opt_in()
    if not saved:
        # Clear an old cursor so a later opt-in on a lower saved-parcel id is
        # included in the next cycle. A database outage must not turn an empty
        # opt-in set into a failed alert run.
        try:
            db = get_async_db()
            await _save_job_state(
                db, checkpoint=0, status="complete", started_at=started_at,
                completed_at=datetime.now(UTC), result={"opted_in_parcels": 0},
            )
        except Exception:
            log.debug("Could not reset the empty parcel-alert checkpoint", exc_info=True)
        return _job_result(
            started_at,
            started_clock,
            saved_parcels=0,
            parcels_processed=0,
            batches=0,
            candidates=0,
            status_rows_updated=0,
            status_write_failures=0,
            notifications_attempted=0,
            notifications_created=0,
            notifications_deduplicated=0,
            notification_write_failures=0,
            lookup_failures=0,
            source_status={"dpc": "unknown", "firms": "unknown"},
            checkpoint_saved_parcel_id=0,
            retry_required=False,
        )

    db = get_async_db()
    checkpoint = await _load_job_checkpoint(db)
    pending = [item for item in saved if int(item["id"]) > checkpoint]
    if not pending:
        # The prior execution completed its last batch but was interrupted
        # before closing the cycle. Start a fresh hourly cycle next time.
        completed_at = datetime.now(UTC)
        await _save_job_state(
            db, checkpoint=0, status="complete", started_at=started_at,
            completed_at=completed_at, result={"opted_in_parcels": len(saved)},
        )
        return _job_result(
            started_at,
            started_clock,
            saved_parcels=len(saved),
            parcels_processed=0,
            batches=0,
            candidates=0,
            status_rows_updated=0,
            status_write_failures=0,
            notifications_attempted=0,
            notifications_created=0,
            notifications_deduplicated=0,
            notification_write_failures=0,
            lookup_failures=0,
            source_status={"dpc": "unknown", "firms": "unknown"},
            checkpoint_saved_parcel_id=0,
            retry_required=False,
        )

    counters: dict[str, int] = {
        "parcels_processed": 0,
        "batches": 0,
        "candidates": 0,
        "status_rows_updated": 0,
        "status_write_failures": 0,
        "notifications_attempted": 0,
        "notifications_created": 0,
        "notifications_deduplicated": 0,
        "notification_write_failures": 0,
        "event_lifecycle_write_failures": 0,
        "lookup_failures": 0,
    }
    source_status = {"dpc": "current", "firms": "current"}
    retry_required = False
    bulletin_lookup_failed = False
    await _save_job_state(
        db, checkpoint=checkpoint, status="running", started_at=started_at,
        completed_at=None, result={"opted_in_parcels": len(saved), **counters},
    )

    try:
        from land_registry import stats_service

        bulletin = await asyncio.to_thread(stats_service.get_criticality_bulletin)
    except Exception:
        log.exception("DPC source-status lookup failed")
        bulletin = {}
        counters["lookup_failures"] += 1
        bulletin_lookup_failed = True
    if not isinstance(bulletin, dict):
        # None is the API helper's "perform the lookup" sentinel. Use an empty
        # payload here to share the one attempted lookup across all parcels.
        bulletin = {}

    for offset in range(0, len(pending), _PARCEL_BATCH_SIZE):
        batch = pending[offset:offset + _PARCEL_BATCH_SIZE]
        batch_ids = [int(item["id"]) for item in batch]
        previous_rows = await db.fetch(
            """SELECT saved_parcel_id, source, source_event_id, severity
               FROM parcel_hazard_alert_events
               WHERE saved_parcel_id = ANY($1::bigint[]) AND status = 'active'""",
            batch_ids,
        )
        candidates: list[dict[str, Any]] = []
        processed: list[dict[str, Any]] = []
        failed_parcel: dict[str, Any] | None = None
        for parcel in batch:
            try:
                candidates.extend(await _candidates_for_parcel(parcel, bulletin=bulletin))
                processed.append(parcel)
            except Exception:
                log.exception("Hazard lookup failed for one opted-in saved parcel")
                failed_parcel = parcel
                counters["lookup_failures"] += 1
                retry_required = True
                break

        evaluated_parcels = processed + ([failed_parcel] if failed_parcel else [])
        evaluated = evaluate_alert_candidates(
            evaluated_parcels, candidates, [dict(item) for item in previous_rows]
        )
        if bulletin_lookup_failed:
            source_status["dpc"] = "unavailable"
            for state in evaluated["parcel_status"].values():
                state["dpc"] = {"status": "unavailable", "freshness": "unknown", "coverage": "unknown"}
        if failed_parcel is not None:
            failed_id = str(failed_parcel.get("id"))
            evaluated["parcel_status"][failed_id] = {
                "dpc": {"status": "unavailable", "freshness": "unknown", "coverage": "unknown"},
                "firms": {"status": "unavailable", "freshness": "unknown", "coverage": "unknown"},
            }
        for family in source_status:
            source_status[family] = _merge_source_status(
                source_status[family], evaluated["source_status"].get(family, "unknown")
            )
        if bulletin_lookup_failed:
            source_status["dpc"] = "unavailable"

        status_saved = await _persist_source_status(evaluated["parcel_status"])
        notification_result = await _persist_notifications(evaluated["notifications"])
        lifecycle_failed = False
        if notification_result["failed"] == 0:
            try:
                await _update_event_lifecycle(
                    [dict(item) for item in previous_rows],
                    candidates,
                    evaluated["source_complete"],
                )
            except Exception:
                log.exception("Could not update saved-parcel alert resolution state")
                lifecycle_failed = True
                counters["event_lifecycle_write_failures"] += 1
        counters["batches"] += 1
        counters["parcels_processed"] += len(processed)
        counters["candidates"] += len(candidates)
        counters["status_rows_updated"] += status_saved
        counters["status_write_failures"] += max(0, len(evaluated["parcel_status"]) - status_saved)
        counters["notifications_attempted"] += notification_result["attempted"]
        counters["notifications_created"] += notification_result["created"]
        counters["notifications_deduplicated"] += notification_result["deduplicated"]
        counters["notification_write_failures"] += notification_result["failed"]

        write_failed = (
            status_saved < len(evaluated["parcel_status"])
            or notification_result["failed"] > 0
            or lifecycle_failed
        )
        if write_failed:
            retry_required = True
        next_checkpoint = checkpoint
        if not write_failed:
            completed_in_batch = processed
            if failed_parcel is None:
                completed_in_batch = batch
            if completed_in_batch:
                next_checkpoint = int(completed_in_batch[-1]["id"])
        checkpoint = next_checkpoint
        checkpoint_status = "retrying" if retry_required else "running"
        await _save_job_state(
            db,
            checkpoint=checkpoint,
            status=checkpoint_status,
            started_at=started_at,
            completed_at=None,
            result={"opted_in_parcels": len(saved), **counters},
        )
        if retry_required:
            break

    if not retry_required:
        checkpoint = 0
        completed_at = datetime.now(UTC)
        await _save_job_state(
            db, checkpoint=0, status="complete", started_at=started_at,
            completed_at=completed_at, result={"opted_in_parcels": len(saved), **counters},
        )
    return _job_result(
        started_at,
        started_clock,
        saved_parcels=len(saved),
        **counters,
        source_status=source_status,
        checkpoint_saved_parcel_id=checkpoint,
        retry_required=retry_required,
    )


async def _run() -> None:
    from land_registry.database import close_database, init_database

    await init_database()
    try:
        from land_registry.parcel_retention import purge_expired_parcel_records

        retention_result = await purge_expired_parcel_records()
        log.info("Parcel retention pass complete: %s", retention_result)
        if not PARCEL_ALERTS_ENABLED:
            log.info("Saved-parcel alert run skipped: backup/restore lifecycle is unverified")
            return
        result = await process_saved_parcel_alerts()
        log.info("Saved-parcel alert run complete: %s", result)
        if result.get("retry_required"):
            raise RuntimeError("Saved-parcel alert run left work checkpointed for retry")
    finally:
        await close_database()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


__all__ = ["evaluate_alert_candidates", "process_saved_parcel_alerts"]
