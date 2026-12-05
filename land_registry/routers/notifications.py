"""User-owned parcel notification reads and acknowledgement."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from land_registry.routers.auth import get_current_user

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
    for key in ("created_at", "read_at", "expires_at"):
        item = value.get(key)
        if isinstance(item, datetime):
            value[key] = (item.replace(tzinfo=UTC) if item.tzinfo is None else item).astimezone(UTC).isoformat()
    return value


@router.get("/notifications", responses={401: {"description": "Authentication required"}})
async def list_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    user=Depends(get_current_user),
):
    rows = await _db().fetch(
        """SELECT id, title, message, notification_type, priority, is_read,
                  is_archived, action_url, action_label, extra_data, created_at, read_at
           FROM notifications
           WHERE user_id = $1 AND is_archived = FALSE AND ($2::boolean = FALSE OR is_read = FALSE)
           ORDER BY created_at DESC, id DESC LIMIT $3""",
        str(user.id),
        unread_only,
        limit,
    )
    return {"items": [_row(row) for row in rows]}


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


__all__ = ["router"]
