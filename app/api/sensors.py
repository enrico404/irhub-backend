from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from app.api.devices import require_access
from app.domain.records import AdapterType, Reading, Sensor
from app.services.sensors import SensorService

router = APIRouter(prefix="/sensors", dependencies=[Depends(require_access)])


class SensorRequest(BaseModel):
    name: str
    adapter_type: AdapterType
    config: dict[str, Any] = Field(default_factory=dict)


class SensorResponse(BaseModel):
    id: str
    name: str
    adapter_type: str
    config: dict[str, Any]


class ReadingRequest(BaseModel):
    temperature_c: float
    humidity_pct: float | None = None


class ReadingResponse(BaseModel):
    id: str
    sensor_id: str
    temperature_c: float
    humidity_pct: float | None
    recorded_at: datetime


def _service(request: Request) -> SensorService:
    service: SensorService = request.app.state.sensors
    return service


def _sensor(sensor: Sensor) -> SensorResponse:
    return SensorResponse(
        id=sensor.id,
        name=sensor.name,
        adapter_type=sensor.adapter_type,
        config=dict(sensor.config),
    )


def _reading(reading: Reading) -> ReadingResponse:
    return ReadingResponse(
        id=reading.id,
        sensor_id=reading.sensor_id,
        temperature_c=reading.temperature_c,
        humidity_pct=reading.humidity_pct,
        recorded_at=reading.recorded_at,
    )


@router.get("")
def list_sensors(request: Request) -> list[SensorResponse]:
    return [_sensor(item) for item in _service(request).list_sensors()]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_sensor(body: SensorRequest, request: Request) -> SensorResponse:
    sensor = _service(request).add_sensor(
        name=body.name,
        adapter_type=body.adapter_type,
        config=body.config,
    )
    return _sensor(sensor)


@router.delete("/{sensor_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_sensor(sensor_id: str, request: Request) -> None:
    _service(request).delete_sensor(sensor_id)


@router.post("/{sensor_id}/readings", status_code=status.HTTP_201_CREATED)
def push_reading(sensor_id: str, body: ReadingRequest, request: Request) -> ReadingResponse:
    reading = _service(request).record(
        sensor_id,
        temperature_c=body.temperature_c,
        humidity_pct=body.humidity_pct,
    )
    return _reading(reading)


@router.post("/{sensor_id}/poll", status_code=status.HTTP_201_CREATED)
def poll_sensor(sensor_id: str, request: Request) -> ReadingResponse:
    return _reading(_service(request).poll(sensor_id))


@router.get("/{sensor_id}/readings")
def list_readings(
    sensor_id: str,
    request: Request,
    hours: int = Query(default=24, ge=1, le=8760),
) -> list[ReadingResponse]:
    return [_reading(item) for item in _service(request).readings(sensor_id, hours=hours)]
