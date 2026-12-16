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
) -> dict:
    """Alerts sent (or last retried) in the past ``hours``, newest first.

    ``total`` counts the whole window, so a reader can tell when ``limit``
    left alerts out; ``undelivered`` counts the ones Telegram never took.
    """
    db = request.app.state.brain_db
    source = source or None
    alerts = db.list_alerts(hours=hours, limit=limit, source=source)
    return {
        "alerts": alerts,
        "returned": len(alerts),
        "total": db.count_alerts(hours=hours, source=source),
        "undelivered": db.count_alerts(hours=hours, source=source, delivered=False),
        "hours": hours,
    }
