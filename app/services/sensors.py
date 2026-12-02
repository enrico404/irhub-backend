from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal, Protocol, overload
from urllib.parse import urlsplit
from uuid import uuid4

from app.adapters.storage import Database
from app.domain.clock import Clock, SystemClock
from app.domain.errors import SensorAdapterUnavailable, SensorNotFound, ValidationError
from app.domain.records import AdapterType, Reading, Sensor
from app.runtime import EventHub

_PUSH_ADAPTERS = frozenset({"push", "manual"})


class JsonHttp(Protocol):
    def get_json(self, url: str, headers: Mapping[str, str]) -> Mapping[str, object]: ...


class SensorService:
    """Push, manual, and polled HTTP sensors. BLE is a documented stub."""

    def __init__(
        self,
        *,
        database: Database,
        http: JsonHttp,
        retention_days: int = 30,
        clock: Clock | None = None,
        events: EventHub | None = None,
    ) -> None:
        self._database = database
        self._http = http
        self._retention_days = retention_days
        self._clock = clock if clock is not None else SystemClock()
        self._events = events

    def list_sensors(self) -> list[Sensor]:
        return self._database.list_sensors()

    def add_sensor(
        self,
        *,
        name: str,
        adapter_type: AdapterType,
        config: Mapping[str, object] | None = None,
    ) -> Sensor:
        sensor = Sensor(
            id=uuid4().hex,
            name=name,
            adapter_type=adapter_type,
            config={} if config is None else config,
        )
        self._database.add_sensor(sensor)
        return sensor

    def delete_sensor(self, sensor_id: str) -> None:
        self._require(sensor_id)
        self._database.delete_sensor(sensor_id)

    def record(
        self,
        sensor_id: str,
        *,
        temperature_c: float,
        humidity_pct: float | None = None,
    ) -> Reading:
        sensor = self._require(sensor_id)
        if sensor.adapter_type == "ble":
            raise SensorAdapterUnavailable()
        if sensor.adapter_type not in _PUSH_ADAPTERS:
            raise ValidationError(
                "errors.sensor.push",
                "This sensor is polled over HTTP and does not accept pushed readings.",
            )
        return self._store(sensor.id, temperature_c=temperature_c, humidity_pct=humidity_pct)

    def poll(self, sensor_id: str) -> Reading:
        sensor = self._require(sensor_id)
        if sensor.adapter_type == "ble":
            raise SensorAdapterUnavailable()
        if sensor.adapter_type != "http_json":
            raise ValidationError(
                "errors.sensor.poll",
                "Only HTTP sensors can be polled.",
            )
        url = _http_url(sensor.config.get("url"))
        headers = _headers(sensor.config.get("headers"))
        body = self._http.get_json(url, headers)
        temperature_key = sensor.config.get("temperature_key", "temperature")
        humidity_key = sensor.config.get("humidity_key")
        humidity = None if humidity_key is None else _number(body, humidity_key, optional=True)
        return self._store(
            sensor.id,
            temperature_c=_number(body, temperature_key, optional=False),
            humidity_pct=humidity,
        )

    def readings(self, sensor_id: str, *, hours: int = 24) -> list[Reading]:
        self._require(sensor_id)
        since = self._clock.now() - timedelta(hours=hours)
        return self._database.list_readings(sensor_id, since=since)

    def purge(self) -> int:
        cutoff = self._clock.now() - timedelta(days=self._retention_days)
        return self._database.delete_readings_before(cutoff)

    def _store(
        self,
        sensor_id: str,
        *,
        temperature_c: float,
        humidity_pct: float | None,
    ) -> Reading:
        reading = Reading(
            id=uuid4().hex,
            sensor_id=sensor_id,
            temperature_c=temperature_c,
            humidity_pct=humidity_pct,
            recorded_at=self._clock.now(),
        )
        self._database.add_reading(reading)
        self._emit(
            {
                "type": "sensor.reading",
                "sensor_id": sensor_id,
                "temperature_c": reading.temperature_c,
            }
        )
        return reading

    def _require(self, sensor_id: str) -> Sensor:
        sensor = self._database.get_sensor(sensor_id)
        if sensor is None:
            raise SensorNotFound()
        return sensor

    def _emit(self, event: dict[str, Any]) -> None:
        if self._events is not None:
            self._events.publish(event)


def _http_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("errors.sensor.url", "Sensor URL is missing")
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("errors.sensor.url", "Sensor URL must be http or https")
    return value.strip()


def _headers(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("errors.sensor.headers", "Sensor headers must be an object")
    headers: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ValidationError("errors.sensor.headers", "Sensor headers must be strings")
        headers[key] = item
    return headers


@overload
def _number(body: Mapping[str, object], key: object, *, optional: Literal[False]) -> float: ...


@overload
def _number(
    body: Mapping[str, object],
    key: object,
    *,
    optional: Literal[True],
) -> float | None: ...


def _number(body: Mapping[str, object], key: object, *, optional: bool) -> float | None:
    if not isinstance(key, str):
        raise ValidationError("errors.sensor.field", "Sensor field name is invalid")
    if key not in body:
        if optional:
            return None
        raise ValidationError("errors.sensor.field", "The sensor response has no temperature")
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError("errors.sensor.field", "The sensor value is not a number")
    return float(value)
