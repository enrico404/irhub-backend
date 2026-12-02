from fastapi import APIRouter
from pydantic import BaseModel

from app.domain.status import application_status

router = APIRouter()


class HealthResponse(BaseModel):
    status: str


@router.get("/health")
def read_health() -> HealthResponse:
    return HealthResponse(status=application_status())
