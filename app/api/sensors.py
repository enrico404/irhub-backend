from datetime import datetime
from math import isfinite
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.api.devices import require_access
from app.domain.records import AdapterType, Reading, Sensor
from app.services.sensors import SensorService

router = APIRouter(prefix="/sensors", dependencies=[Depends(require_access)])


class SensorRequest(BaseModel):
    name: str
    adapter_type: AdapterType
    config: dict[str, Any] = Field(default_factory=dict)


class UpdateSensorRequest(BaseModel):
    name: str


class SensorResponse(BaseModel):
    id: str
    name: str
    adapter_type: str
    config: dict[str, Any]
    temperature_c: float | None = None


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


def _public_config(config: dict[str, Any]) -> dict[str, Any]:
    visible = dict(config)
    if "password" in visible:
        visible["password_set"] = bool(visible["password"])
        del visible["password"]
    headers = visible.get("headers")
    if isinstance(headers, dict):
        visible["headers"] = {str(key): "***" for key in headers}
    return visible


def _sensor(request: Request, sensor: Sensor) -> SensorResponse:
    reading = _service(request).latest_reading(sensor.id)
    return SensorResponse(
        id=sensor.id,
        name=sensor.name,
        adapter_type=sensor.adapter_type,
        config=_public_config(dict(sensor.config)),
        temperature_c=None if reading is None else reading.temperature_c,
    )


def _reading(reading: Reading) -> ReadingResponse:
    return ReadingResponse(
        id=reading.id,
        sensor_id=reading.sensor_id,
        temperature_c=reading.temperature_c,
        humidity_pct=reading.humidity_pct,
        recorded_at=reading.recorded_at,
    )


class TapoDiscoverRequest(BaseModel):
    host: str
    username: str
    password: str = ""


class TapoAccountResponse(BaseModel):
    host: str
    username: str
    password_set: bool


class TapoHubDiscoverRequest(BaseModel):
    timeout: float = Field(default=5, ge=1, le=30)

    @field_validator("timeout")
    @classmethod
    def timeout_is_finite(cls, value: float) -> float:
        if not isfinite(value):
            raise ValueError("timeout must be finite")
        return value


class TapoHubResponse(BaseModel):
    ip: str
    mac: str
    model: str
    name: str


class TapoChildResponse(BaseModel):
    child_id: str
    name: str
    model: str
    temperature_c: float | None
    humidity_pct: float | None


@router.get("/tapo/account")
def saved_tapo_account(request: Request) -> TapoAccountResponse | None:
    account = _service(request).tapo_account()
    if account is None:
        return None
    host, username = account
    return TapoAccountResponse(host=host, username=username, password_set=True)


@router.post("/tapo/hubs")
def discover_tapo_hubs(body: TapoHubDiscoverRequest, request: Request) -> list[TapoHubResponse]:
    found = _service(request).discover_hubs(body.timeout)
    return [
        TapoHubResponse(
            ip=item.ip,
            mac=item.mac,
            model=item.model,
            name=item.name,
        )
        for item in found
    ]


@router.post("/tapo")
def discover_tapo(body: TapoDiscoverRequest, request: Request) -> list[TapoChildResponse]:
    children = _service(request).discover_tapo(
        host=body.host,
        username=body.username,
        password=body.password,
    )
    return [
        TapoChildResponse(
            child_id=item.child_id,
            name=item.name,
            model=item.model,
            temperature_c=item.temperature_c,
            humidity_pct=item.humidity_pct,
        )
        for item in children
    ]


@router.get("")
def list_sensors(request: Request) -> list[SensorResponse]:
    return [_sensor(request, item) for item in _service(request).list_sensors()]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_sensor(body: SensorRequest, request: Request) -> SensorResponse:
    sensor = _service(request).add_sensor(
        name=body.name,
        adapter_type=body.adapter_type,
        config=body.config,
    )
    return _sensor(request, sensor)


@router.patch("/{sensor_id}")
def update_sensor(sensor_id: str, body: UpdateSensorRequest, request: Request) -> SensorResponse:
    sensor = _service(request).update_sensor(sensor_id, name=body.name)
    return _sensor(request, sensor)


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
