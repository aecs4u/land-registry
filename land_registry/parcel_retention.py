"""Bounded cleanup for user-owned parcel documents and resolved alerts."""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


async def purge_expired_document_archives(*, owner_user_id: str | None = None, limit: int = 100) -> dict[str, int]:
    """Delete expired PDFs before removing their archive and canonical rows.

    Rows are hidden as soon as their expiry time passes. ``delete_requested``
    makes a storage failure retryable without making the archive downloadable.
    """
    from land_registry.database import get_async_db

    db = get_async_db()
    async with db.get_connection() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """SELECT id, owner_user_id, storage_key, canonical_document_id
                   FROM parcel_document_archives
                   WHERE (expires_at <= CURRENT_TIMESTAMP OR delete_requested IS TRUE)
                     AND (delete_requested IS FALSE
                          OR updated_at <= CURRENT_TIMESTAMP - INTERVAL '15 minutes')
                     AND ($1::text IS NULL OR owner_user_id = $1)
                   ORDER BY expires_at, id
                   LIMIT $2
                   FOR UPDATE SKIP LOCKED""",
                owner_user_id,
                max(1, min(int(limit), 500)),
            )
            for row in rows:
                await conn.execute(
                    """UPDATE parcel_document_archives SET delete_requested = TRUE,
                              updated_at = CURRENT_TIMESTAMP
                       WHERE id = $1 AND owner_user_id = $2""",
                    row["id"],
                    row["owner_user_id"],
                )

    deleted = 0
    failed = 0
    for row in rows:
        try:
            storage_key = row.get("storage_key")
            if storage_key:
                from land_registry.storage import delete_file, file_exists

                outcome = await delete_file(str(storage_key))
                if outcome is False and await file_exists(str(storage_key)):
                    raise RuntimeError("Storage adapter did not delete the expired PDF")

            canonical_id = row.get("canonical_document_id")
            async with db.get_connection() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM parcel_document_archives WHERE id = $1 AND owner_user_id = $2",
                        row["id"],
                        row["owner_user_id"],
                    )
                    if canonical_id:
                        await conn.execute("DELETE FROM canonical_document_links WHERE document_id = $1", canonical_id)
                        await conn.execute("DELETE FROM canonical_document_versions WHERE document_id = $1", canonical_id)
                        await conn.execute("DELETE FROM canonical_documents WHERE id = $1", canonical_id)
            deleted += 1
        except Exception:
            failed += 1
            log.exception("Could not purge expired parcel document archive id=%s", row.get("id"))
    return {"selected": len(rows), "deleted": deleted, "failed": failed}


async def purge_resolved_alert_events(*, limit: int = 500) -> dict[str, int]:
    """Remove resolved alert events and their notification after 90 days."""
    from land_registry.database import get_async_db

    db = get_async_db()
    async with db.get_connection() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """SELECT id, notification_id
                   FROM parcel_hazard_alert_events
                   WHERE status = 'resolved'
                     AND resolved_at <= CURRENT_TIMESTAMP - INTERVAL '90 days'
                   ORDER BY resolved_at, id
                   LIMIT $1
                   FOR UPDATE SKIP LOCKED""",
                max(1, min(int(limit), 2000)),
            )
            for row in rows:
                if row.get("notification_id") is not None:
                    await conn.execute("DELETE FROM notifications WHERE id = $1", row["notification_id"])
                await conn.execute("DELETE FROM parcel_hazard_alert_events WHERE id = $1", row["id"])
    return {"selected": len(rows), "deleted": len(rows)}


async def purge_expired_parcel_records() -> dict[str, Any]:
    """Run one bounded pass of every application-level parcel retention rule."""
    documents = await purge_expired_document_archives()
    alerts = await purge_resolved_alert_events()
    return {"documents": documents, "resolved_alerts": alerts}


__all__ = [
    "purge_expired_document_archives",
    "purge_expired_parcel_records",
    "purge_resolved_alert_events",
]
