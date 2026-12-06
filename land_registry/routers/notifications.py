"""User-owned parcel notification reads and acknowledgement."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from land_registry.routers.auth import get_current_superuser, get_current_user

router = APIRouter()


def _db():
    from land_registry.routers.api import _saved_parcels_use_postgres
    from land_registry.database import get_async_db

    if not _saved_parcels_use_postgres():
        raise HTTPException(status_code=503, detail="Notifications require the configured PostgreSQL store")
    return get_async_db()


def _row(row: Any) -> dict[str, Any]:
    value = dict(row)
    extra = value.get("extra_data")
    if isinstance(extra, str):
        import json

        try:
            value["extra_data"] = json.loads(extra)
        except json.JSONDecodeError:
            value["extra_data"] = {}
    for key in ("created_at", "read_at", "expires_at", "resolved_at"):
        item = value.get(key)
        if isinstance(item, datetime):
            value[key] = (item.replace(tzinfo=UTC) if item.tzinfo is None else item).astimezone(UTC).isoformat()
    return value


def _iso_timestamp(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return str(value) if value is not None else None
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return normalized.astimezone(UTC).isoformat()


@router.get("/notifications", responses={401: {"description": "Authentication required"}})
async def list_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    user=Depends(get_current_user),
):
    rows = await _db().fetch(
        """SELECT notification.id, notification.title, notification.message,
                  notification.notification_type, notification.priority,
                  notification.is_read, notification.is_archived,
                  notification.action_url, notification.action_label,
                  notification.extra_data, notification.created_at, notification.read_at,
                  event.status AS alert_status, event.resolved_at
           FROM notifications AS notification
           LEFT JOIN parcel_hazard_alert_events AS event
             ON event.notification_id = notification.id
           WHERE notification.user_id = $1 AND notification.is_archived = FALSE
             AND ($2::boolean = FALSE OR notification.is_read = FALSE)
             AND NOT EXISTS (
                 SELECT 1 FROM parcel_hazard_alert_events AS alert
                 WHERE alert.notification_id = notification.id
                   AND alert.status = 'resolved'
                   AND alert.resolved_at <= CURRENT_TIMESTAMP - INTERVAL '90 days'
             )
           ORDER BY notification.created_at DESC, notification.id DESC LIMIT $3""",
        str(user.id),
        unread_only,
        limit,
    )
    return {"items": [_row(row) for row in rows]}


@router.get("/notifications/ops/parcel-alerts")
async def parcel_alert_job_status(_user=Depends(get_current_superuser)):
    """Return aggregate alert-job health for operators, without parcel data."""
    row = await _db().fetchrow(
        """SELECT run_started_at, run_completed_at, last_status,
                  last_result, updated_at
           FROM parcel_alert_job_state
           WHERE job_name = $1""",
        "saved_parcel_hazard_alerts",
    )
    if row is None:
        return {
            "job_name": "saved_parcel_hazard_alerts",
            "status": "not_run",
            "run_started_at": None,
            "run_completed_at": None,
            "state_updated_at": None,
            "state_age_seconds": None,
            "result": {},
        }

    result = row.get("last_result") or {}
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            result = {}
    if not isinstance(result, dict):
        result = {}

    updated_at = row.get("updated_at")
    updated_at_dt = updated_at
    if isinstance(updated_at_dt, datetime) and updated_at_dt.tzinfo is None:
        updated_at_dt = updated_at_dt.replace(tzinfo=UTC)
    age_seconds = (
        max(0, int((datetime.now(UTC) - updated_at_dt.astimezone(UTC)).total_seconds()))
        if isinstance(updated_at_dt, datetime) else None
    )
    # Only expose bounded operational counters and source-state labels. Do not
    # return raw event payloads, parcel references or user-owned identifiers.
    result_fields = (
        "opted_in_parcels",
        "parcels_processed",
        "batches",
        "candidates",
        "status_write_failures",
        "notifications_attempted",
        "notifications_created",
        "notifications_deduplicated",
        "notification_write_failures",
        "event_lifecycle_write_failures",
        "lookup_failures",
        "source_status",
        "retry_required",
    )
    public_result = {key: result[key] for key in result_fields if key in result}
    return {
        "job_name": "saved_parcel_hazard_alerts",
        "status": row.get("last_status") or "unknown",
        "run_started_at": _iso_timestamp(row.get("run_started_at")),
        "run_completed_at": _iso_timestamp(row.get("run_completed_at")),
        "state_updated_at": _iso_timestamp(updated_at),
        "state_age_seconds": age_seconds,
        "result": public_result,
    }


@router.patch("/notifications/{notification_id}/read", responses={401: {"description": "Authentication required"}, 404: {"description": "Notification not found"}})
async def mark_notification_read(notification_id: int, user=Depends(get_current_user)):
    row = await _db().fetchrow(
        """UPDATE notifications SET is_read = TRUE, read_at = COALESCE(read_at, $1)
           WHERE id = $2 AND user_id = $3 RETURNING id, is_read, read_at""",
        datetime.now(UTC),
        notification_id,
        str(user.id),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return _row(row)


@router.patch("/notifications/{notification_id}/resolve", responses={401: {"description": "Authentication required"}, 404: {"description": "Parcel alert not found"}})
async def resolve_parcel_alert(notification_id: int, user=Depends(get_current_user)):
    """Resolve one owned parcel alert and begin its 90-day retention window."""
    db = _db()
    async with db.get_connection() as conn:
        async with conn.transaction():
            alert = await conn.fetchrow(
                """SELECT event.id, event.status, event.resolved_at
                   FROM notifications AS notification
                   JOIN parcel_hazard_alert_events AS event
                     ON event.notification_id = notification.id
                   WHERE notification.id = $1 AND notification.user_id = $2
                   FOR UPDATE OF notification, event""",
                notification_id,
                str(user.id),
            )
            if alert is None:
                raise HTTPException(status_code=404, detail="Parcel alert not found")
            if alert["status"] != "resolved":
                alert = await conn.fetchrow(
                    """UPDATE parcel_hazard_alert_events
                       SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP,
                           resolution_source = 'user'
                       WHERE id = $1 AND status = 'active'
                       RETURNING id, status, resolved_at""",
                    alert["id"],
                )
                await conn.execute(
                    """UPDATE notifications SET is_read = TRUE,
                              read_at = COALESCE(read_at, CURRENT_TIMESTAMP)
                       WHERE id = $1 AND user_id = $2""",
                    notification_id,
                    str(user.id),
                )
    return {
        "notification_id": notification_id,
        "status": alert["status"],
        "resolved_at": _iso_timestamp(alert.get("resolved_at")),
    }


__all__ = ["router"]
