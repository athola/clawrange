"""``GET /alerts``: the alert log (TR-030), for the Claude connector.

Every message ClawRange sent to Telegram, newest first, with whether
Telegram took it. Bearer-only, like every route ``auth.is_public``
does not name. Alert text can quote outside content (post titles, task
results), so a reader treats it as data.
"""

from typing import Annotated

from fastapi import APIRouter, Query, Request

router = APIRouter(tags=["alerts"])


@router.get("/alerts")
def list_alerts(
    request: Request,
    hours: Annotated[int, Query(ge=1, le=24 * 30)] = 24,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    source: str | None = None,
    undelivered_hours: Annotated[int | None, Query(ge=1, le=24 * 30)] = None,
) -> dict:
    """Alerts sent (or last retried) in the past ``hours``, newest first.

    ``total`` counts the whole window, so a reader can tell when ``limit``
    left alerts out. ``undelivered`` counts the ones Telegram never took
    over ``undelivered_hours`` (default ``hours``): an alert nobody saw
    stays worth mentioning after the main window has moved past it.
    ``oldest_undelivered_at`` is the first attempt of the oldest of them.
    """
    db = request.app.state.brain_db
    source = source or None
    missed_hours = undelivered_hours or hours
    alerts = db.list_alerts(hours=hours, limit=limit, source=source)
    return {
        "alerts": alerts,
        "returned": len(alerts),
        "total": db.count_alerts(hours=hours, source=source),
        "undelivered": db.count_alerts(
            hours=missed_hours, source=source, delivered=False
        ),
        "undelivered_hours": missed_hours,
        "oldest_undelivered_at": db.oldest_undelivered(
            hours=missed_hours, source=source
        ),
        "hours": hours,
    }
