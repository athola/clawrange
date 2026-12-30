"""Read a request body that must be a JSON object."""

from typing import Any

from fastapi import HTTPException, Request


async def json_object(request: Request) -> dict[str, Any]:
    """The body as a dict; 400 when it is not JSON or not an object."""
    try:
        raw = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return raw
