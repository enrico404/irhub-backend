from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.api.devices import require_access
from app.domain.errors import ValidationError
from app.domain.records import Event

router = APIRouter(prefix="/events", dependencies=[Depends(require_access)])


class EventResponse(BaseModel):
    id: str
    logged_at: datetime
    level: str
    category: str
    message: str
    data: dict[str, Any]


def _event(event: Event) -> EventResponse:
    return EventResponse(
        id=event.id,
        logged_at=event.logged_at,
        level=event.level,
        category=event.category,
        message=event.message,
        data=dict(event.data),
    )


@router.get("")
def list_events(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[EventResponse]:
    category = request.query_params.get("category")
    if category is not None and not category.strip():
        raise ValidationError("errors.event.category", "Category is required")
    events = request.app.state.database.list_events(
        limit=limit,
        category=None if category is None else category.strip(),
    )
    return [_event(event) for event in events]
