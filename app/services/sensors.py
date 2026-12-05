import sqlite3
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal, Protocol, overload
from urllib.parse import urlsplit
from uuid import uuid4

from app.adapters.sensors.tapo import TapoChild, TapoHub, TapoReader
from app.adapters.storage import Database
from app.domain.clock import Clock, SystemClock
from app.domain.errors import (
    SensorAdapterUnavailable,
    SensorInUse,
    SensorNotFound,
    SensorPollFailed,
    ValidationError,
)
from app.domain.records import AdapterType, Reading, Sensor, require_ipv4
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
        tapo: TapoReader | None = None,
    ) -> None:
        self._database = database
        self._http = http
        self._retention_days = retention_days
        self._clock = clock if clock is not None else SystemClock()
        self._events = events
        self._tapo = tapo
        self._failing: set[str] = set()

    def list_sensors(self) -> list[Sensor]:
        return self._database.list_sensors()

    def latest_reading(self, sensor_id: str) -> Reading | None:
        return self._database.latest_reading(sensor_id)

    def add_sensor(
        self,
        *,
        name: str,
        adapter_type: AdapterType,
        config: Mapping[str, object] | None = None,
    ) -> Sensor:
        config = {} if config is None else dict(config)
        if adapter_type == "tapo":
            password = config.get("password")
            host = config.get("host")
            username = config.get("username")
            if (
                (not isinstance(password, str) or not password)
                and isinstance(host, str)
                and isinstance(username, str)
            ):
                try:
                    saved = self._saved_tapo_password(host, username)
                except ValidationError:
                    saved = ""
                if saved:
                    config["password"] = saved
            config = _tapo_config(config)
        sensor = Sensor(
            id=uuid4().hex,
            name=name,
            adapter_type=adapter_type,
            config=config,
        )
        self._database.add_sensor(sensor)
        return sensor

    def update_sensor(self, sensor_id: str, *, name: str) -> Sensor:
        current = self._require(sensor_id)
        updated = Sensor(
            id=current.id,
            name=name,
            adapter_type=current.adapter_type,
            config=current.config,
        )
        self._database.update_sensor(updated)
        return updated

    def delete_sensor(self, sensor_id: str) -> None:
        self._require(sensor_id)
        try:
            self._database.delete_sensor(sensor_id)
        except sqlite3.IntegrityError:
            raise SensorInUse() from None
        self._failing.discard(sensor_id)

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

    def tapo_account(self) -> tuple[str, str] | None:
        for sensor in self.list_sensors():
            if sensor.adapter_type != "tapo":
                continue
            host = sensor.config.get("host")
            username = sensor.config.get("username")
            host_ok = isinstance(host, str) and bool(host.strip())
            user_ok = isinstance(username, str) and bool(username.strip())
            if host_ok and user_ok:
                return require_ipv4(str(host)), str(username).strip()
        return None

    def discover_tapo(
        self,
        *,
        host: str,
        username: str,
        password: str,
    ) -> list[TapoChild]:
        require_ipv4(host)
        saved = self._saved_tapo_password(host, username)
        secret = password or saved
        if not username.strip() or not secret:
            raise ValidationError("errors.tapo.account", "The Tapo account is required")
        if self._tapo is None:
            raise SensorPollFailed()
        return self._tapo.children(host.strip(), username.strip(), secret)

    def _saved_tapo_password(self, host: str, username: str) -> str:
        wanted_host = require_ipv4(host)
        wanted_user = username.strip()
        for sensor in self.list_sensors():
            if sensor.adapter_type != "tapo":
                continue
            config = sensor.config
            if config.get("host") == wanted_host and config.get("username") == wanted_user:
                saved = config.get("password")
                if isinstance(saved, str) and saved:
                    return saved
        return ""

    def discover_hubs(self, timeout: float) -> list[TapoHub]:
        if self._tapo is None:
            raise SensorPollFailed()
        return list(self._tapo.hubs(timeout))

    def poll_saved(self) -> None:
        groups: dict[tuple[str, str, str], list[tuple[Sensor, str]]] = {}
        for sensor in self.list_sensors():
            if sensor.adapter_type == "http_json":
                self._poll_quiet(sensor.id)
            elif sensor.adapter_type == "tapo":
                self._queue_tapo(sensor, groups)
        for (host, username, password), items in groups.items():
            try:
                if self._tapo is None:
                    raise SensorPollFailed()
                children = self._tapo.children(host, username, password)
            except Exception:
                for sensor, _child_id in items:
                    self._fail(sensor.id)
                continue
            found = {item.child_id: item for item in children}
            for sensor, child_id in items:
                match = found.get(child_id)
                if match is None or match.temperature_c is None:
                    self._fail(sensor.id)
                    continue
                self._recover(sensor.id)
                self._store(
                    sensor.id,
                    temperature_c=match.temperature_c,
                    humidity_pct=match.humidity_pct,
                )

    def poll(self, sensor_id: str) -> Reading:
        sensor = self._require(sensor_id)
        if sensor.adapter_type == "ble":
            raise SensorAdapterUnavailable()
        if sensor.adapter_type == "tapo":
            return self._poll_tapo(sensor)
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
        previous = self._database.latest_reading(sensor_id)
        self._database.add_reading(reading)
        # The hub reports tenths of a degree. A 0.2 threshold swallowed half of
        # them, so the screen kept showing the old value: notify on any change.
        changed = previous is None or round(previous.temperature_c, 1) != round(
            reading.temperature_c, 1
        )
        quiet_for = timedelta(0) if previous is None else reading.recorded_at - previous.recorded_at
        if changed or quiet_for >= timedelta(minutes=10):
            self._emit(
                {
                    "type": "sensor.reading",
                    "sensor_id": sensor_id,
                    "temperature_c": reading.temperature_c,
                }
            )
        return reading

    def _poll_tapo(self, sensor: Sensor) -> Reading:
        if self._tapo is None:
            raise SensorPollFailed()
        config = _tapo_config(dict(sensor.config))
        children = self._tapo.children(
            str(config["host"]),
            str(config["username"]),
            str(config["password"]),
        )
        match = next((item for item in children if item.child_id == config["child_id"]), None)
        if match is None or match.temperature_c is None:
            raise SensorPollFailed()
        return self._store(
            sensor.id,
            temperature_c=match.temperature_c,
            humidity_pct=match.humidity_pct,
        )

    def _queue_tapo(
        self,
        sensor: Sensor,
        groups: dict[tuple[str, str, str], list[tuple[Sensor, str]]],
    ) -> None:
        try:
            config = _tapo_config(dict(sensor.config))
        except Exception:
            self._fail(sensor.id)
            return
        key = (str(config["host"]), str(config["username"]), str(config["password"]))
        groups.setdefault(key, []).append((sensor, str(config["child_id"])))

    def _poll_quiet(self, sensor_id: str) -> None:
        try:
            self.poll(sensor_id)
        except Exception:
            self._fail(sensor_id)
        else:
            self._recover(sensor_id)

    def _fail(self, sensor_id: str) -> None:
        if sensor_id in self._failing:
            return
        self._failing.add(sensor_id)
        self._emit(
            {
                "type": "sensor.poll_failed",
                "level": "ERROR",
                "sensor_id": sensor_id,
            }
        )

    def _recover(self, sensor_id: str) -> None:
        self._failing.discard(sensor_id)

    def _require(self, sensor_id: str) -> Sensor:
        sensor = self._database.get_sensor(sensor_id)
        if sensor is None:
            raise SensorNotFound()
        return sensor

    def _emit(self, event: dict[str, Any]) -> None:
        if self._events is not None:
            self._events.publish(event)


def _tapo_config(config: Mapping[str, object]) -> dict[str, object]:
    host = config.get("host")
    username = config.get("username")
    password = config.get("password")
    child_id = config.get("child_id")
    if not isinstance(host, str) or not isinstance(username, str) or not isinstance(password, str):
        raise ValidationError("errors.tapo.account", "The Tapo hub account is incomplete")
    if not isinstance(child_id, str) or not child_id.strip():
        raise ValidationError("errors.tapo.sensor", "Choose a Tapo temperature sensor")
    if not username.strip() or not password:
        raise ValidationError("errors.tapo.account", "The Tapo hub account is incomplete")
    return {
        "host": require_ipv4(host),
        "username": username.strip(),
        "password": password,
        "child_id": child_id.strip(),
    }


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
