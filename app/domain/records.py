from builtins import type as type_of
from collections.abc import Mapping
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.domain.errors import ValidationError
from app.ir.frames import IrFrameError, decode_pulses, frame_from_hex, frame_to_hex

DeviceModel = Literal["rm3_mini", "rm4_mini", "unknown"]
AuthState = Literal["unknown", "authenticated", "locked", "failed"]
MissedPolicy = Literal["skip", "recover"]
StepType = Literal[
    "send_code",
    "send_code_name",
    "climate_temp",
    "climate_step",
    "wait",
    "follow_me_enable",
    "follow_me_disable",
]
AdapterType = Literal["push", "http_json", "manual", "ble", "tapo"]
CodecType = Literal["lookup_table", "protocol"]
FollowMeMode = Literal["live", "dry_run"]
RunOutcome = Literal["success", "failed", "skipped"]
EventLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

_MODELS = frozenset({"rm3_mini", "rm4_mini", "unknown"})
_AUTH_STATES = frozenset({"unknown", "authenticated", "locked", "failed"})
_STEP_TYPES = frozenset(
    {
        "send_code",
        "send_code_name",
        "climate_temp",
        "climate_step",
        "wait",
        "follow_me_enable",
        "follow_me_disable",
    }
)
_ADAPTERS = frozenset({"push", "http_json", "manual", "ble", "tapo"})
_CODEC_TYPES = frozenset({"lookup_table", "protocol"})
_MODES = frozenset({"live", "dry_run"})
_OUTCOMES = frozenset({"success", "failed", "skipped"})
_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})
_STEP_FIELDS = {
    "send_code": "code_id",
    "wait": "seconds",
    "follow_me_enable": "profile_id",
    "follow_me_disable": "profile_id",
}
_TEMPERATURES = frozenset(range(17, 31))


def _fail(key: str, message: str) -> ValidationError:
    return ValidationError(key, message)


def _identifier(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise _fail("errors.id", "Identifier is required")
    return stripped


def _name(value: str, *, key: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise _fail(key, "Name is required")
    return stripped


def _aware(value: datetime, *, key: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise _fail(key, "Timestamp must include a timezone")
    return value


def require_ipv4(value: str) -> str:
    return _ipv4(value)


def _ipv4(value: str) -> str:
    parts = value.split(".")
    if len(parts) != 4:
        raise _fail("errors.ip", "IP address must be an IPv4 address")
    numbers: list[str] = []
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            raise _fail("errors.ip", "IP address must be an IPv4 address")
        number = int(part)
        if number > 255:
            raise _fail("errors.ip", "IP address must be an IPv4 address")
        numbers.append(str(number))
    return ".".join(numbers)


def _mac(value: str) -> str:
    parts = value.strip().lower().replace("-", ":").split(":")
    if len(parts) != 6 or any(
        len(part) != 2 or any(c not in "0123456789abcdef" for c in part) for part in parts
    ):
        raise _fail("errors.mac", "MAC address is invalid")
    return ":".join(parts)


def _choice(value: str, allowed: frozenset[str], *, key: str) -> str:
    if value not in allowed:
        raise _fail(key, "Value is not allowed")
    return value


def _copy_map(value: Mapping[str, object]) -> dict[str, object]:
    return dict(value)


class Device:
    def __init__(
        self,
        *,
        id: str,
        name: str,
        ip: str,
        mac: str,
        model: DeviceModel,
        devtype: int,
        auth_state: AuthState,
        last_seen_at: datetime | None,
        created_at: datetime,
    ) -> None:
        self.id = _identifier(id)
        self.name = _name(name, key="errors.device.name")
        self.ip = _ipv4(ip)
        self.mac = _mac(mac)
        self.model = _choice(model, _MODELS, key="errors.device.model")
        if type_of(devtype) is not int or devtype < 0 or devtype > 65535:
            raise _fail("errors.device.devtype", "Device type is out of range")
        self.devtype = devtype
        self.auth_state = _choice(auth_state, _AUTH_STATES, key="errors.device.auth_state")
        self.last_seen_at = (
            None if last_seen_at is None else _aware(last_seen_at, key="errors.timestamp")
        )
        self.created_at = _aware(created_at, key="errors.timestamp")


class Remote:
    def __init__(
        self,
        *,
        id: str,
        device_id: str,
        name: str,
        icon: str,
        sort_order: int,
        sensor_id: str | None = None,
        target_c: int = 22,
        fan_level: str = "auto",
        power: str = "unknown",
        brand: str = "midea",
    ) -> None:
        self.id = _identifier(id)
        self.device_id = _identifier(device_id)
        self.name = _name(name, key="errors.remote.name")
        self.icon = _name(icon, key="errors.remote.icon")
        if type_of(sort_order) is not int or sort_order < 0:
            raise _fail("errors.remote.order", "Sort order cannot be negative")
        self.sort_order = sort_order
        self.sensor_id = None if sensor_id is None else _identifier(sensor_id)
        if type_of(target_c) is not int or not 16 <= target_c <= 30:
            raise _fail("errors.remote.target", "Target temperature must be between 16 and 30")
        self.target_c = target_c
        if fan_level not in {"auto", "1", "2", "3"}:
            raise _fail("errors.remote.fan", "Fan level must be auto, 1, 2, or 3")
        self.fan_level = fan_level
        if power not in {"on", "off", "unknown"}:
            raise _fail("errors.remote.power", "Power must be on, off, or unknown")
        self.power = power
        if brand not in {"midea", "other"}:
            raise _fail("errors.remote.brand", "Brand must be midea or other")
        self.brand = brand


class Code:
    def __init__(
        self,
        *,
        id: str,
        remote_id: str,
        name: str,
        frame_hex: str,
        pulses_us: tuple[int, ...],
        label: str | None,
        created_at: datetime,
    ) -> None:
        self.id = _identifier(id)
        self.remote_id = _identifier(remote_id)
        self.name = _name(name, key="errors.code.name")
        try:
            packet = frame_from_hex(frame_hex)
            decoded = tuple(decode_pulses(packet))
        except IrFrameError as err:
            raise _fail("errors.code.frame", "IR frame is invalid") from err
        if tuple(pulses_us) != decoded:
            raise _fail("errors.code.pulses", "Pulse durations do not match the frame")
        self.frame_hex = frame_to_hex(packet)
        self.pulses_us = decoded
        self.label = None if label is None or not label.strip() else label.strip()
        self.created_at = _aware(created_at, key="errors.timestamp")


class Routine:
    def __init__(
        self,
        *,
        id: str,
        name: str,
        enabled: bool,
        timezone: str,
        missed_policy: MissedPolicy,
        recover_within_minutes: int | None,
        created_at: datetime,
    ) -> None:
        self.id = _identifier(id)
        self.name = _name(name, key="errors.routine.name")
        if type_of(enabled) is not bool:
            raise _fail("errors.routine.enabled", "Enabled must be true or false")
        self.enabled = enabled
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError as err:
            raise _fail("errors.routine.timezone", "Unknown timezone") from err
        self.timezone = timezone
        if missed_policy not in {"skip", "recover"}:
            raise _fail("errors.routine.missed_policy", "Unknown missed-run policy")
        if missed_policy == "skip" and recover_within_minutes is not None:
            raise _fail("errors.routine.recover", "Skip policy cannot include a recovery window")
        if missed_policy == "recover" and (
            type_of(recover_within_minutes) is not int or recover_within_minutes < 1
        ):
            raise _fail("errors.routine.recover", "Recovery window must be at least one minute")
        self.missed_policy: MissedPolicy = missed_policy
        self.recover_within_minutes = recover_within_minutes
        self.created_at = _aware(created_at, key="errors.timestamp")


class RoutineTrigger:
    def __init__(
        self,
        *,
        id: str,
        routine_id: str,
        type: Literal["time"],
        weekdays: tuple[int, ...],
        hour: int,
        minute: int,
    ) -> None:
        self.id = _identifier(id)
        self.routine_id = _identifier(routine_id)
        if type != "time":
            raise _fail("errors.trigger.type", "Only time triggers are supported")
        self.type: Literal["time"] = type
        if (
            not weekdays
            or len(set(weekdays)) != len(weekdays)
            or any(day not in range(7) for day in weekdays)
        ):
            raise _fail(
                "errors.trigger.weekdays", "Weekdays must be unique values from Monday to Sunday"
            )
        self.weekdays = tuple(sorted(weekdays))
        if (
            type_of(hour) is not int
            or hour not in range(24)
            or type_of(minute) is not int
            or minute not in range(60)
        ):
            raise _fail("errors.trigger.time", "Hour or minute is out of range")
        self.hour = hour
        self.minute = minute


class RoutineStep:
    def __init__(
        self,
        *,
        id: str,
        trigger_id: str,
        position: int,
        type: StepType,
        params: Mapping[str, object],
    ) -> None:
        self.id = _identifier(id)
        self.trigger_id = _identifier(trigger_id)
        if type_of(position) is not int or position < 0:
            raise _fail("errors.step.position", "Step position cannot be negative")
        self.position = position
        if type not in _STEP_TYPES:
            raise _fail("errors.step.type", "Unknown step type")
        self.type: StepType = type
        self.params = _step_params(type, params)


class RoutineRun:
    def __init__(
        self,
        *,
        id: str,
        routine_id: str,
        started_at: datetime,
        outcome: RunOutcome,
        error_detail: str | None,
    ) -> None:
        self.id = _identifier(id)
        self.routine_id = _identifier(routine_id)
        self.started_at = _aware(started_at, key="errors.timestamp")
        if outcome not in _OUTCOMES:
            raise _fail("errors.run.outcome", "Unknown run outcome")
        detail = None if error_detail is None else error_detail.strip()
        if outcome == "failed" and not detail:
            raise _fail("errors.run.error", "A failed run needs an error detail")
        if outcome != "failed" and detail:
            raise _fail("errors.run.error", "Only a failed run can include an error detail")
        self.outcome: RunOutcome = outcome
        self.error_detail = detail


class Sensor:
    def __init__(
        self, *, id: str, name: str, adapter_type: AdapterType, config: Mapping[str, object]
    ) -> None:
        self.id = _identifier(id)
        self.name = _name(name, key="errors.sensor.name")
        if adapter_type not in _ADAPTERS:
            raise _fail("errors.sensor.adapter", "Unknown sensor adapter")
        self.adapter_type: AdapterType = adapter_type
        self.config = _copy_map(config)


class Reading:
    def __init__(
        self,
        *,
        id: str,
        sensor_id: str,
        temperature_c: float,
        humidity_pct: float | None,
        recorded_at: datetime,
    ) -> None:
        self.id = _identifier(id)
        self.sensor_id = _identifier(sensor_id)
        if isinstance(temperature_c, bool) or not isinstance(temperature_c, (int, float)):
            raise _fail("errors.reading.temperature", "Temperature must be a number")
        temperature = float(temperature_c)
        if temperature != temperature or temperature in {float("inf"), float("-inf")}:
            raise _fail("errors.reading.temperature", "Temperature must be finite")
        self.temperature_c = temperature
        if humidity_pct is not None and (
            isinstance(humidity_pct, bool)
            or not isinstance(humidity_pct, (int, float))
            or not 0 <= float(humidity_pct) <= 100
        ):
            raise _fail("errors.reading.humidity", "Humidity must be between 0 and 100")
        self.humidity_pct = None if humidity_pct is None else float(humidity_pct)
        self.recorded_at = _aware(recorded_at, key="errors.timestamp")


class Codec:
    def __init__(
        self, *, id: str, name: str, type: CodecType, config: Mapping[str, object]
    ) -> None:
        self.id = _identifier(id)
        self.name = _name(name, key="errors.codec.name")
        if type not in _CODEC_TYPES:
            raise _fail("errors.codec.type", "Unknown codec type")
        self.type: CodecType = type
        self.config = _copy_map(config)


class FollowMeProfile:
    def __init__(
        self,
        *,
        id: str,
        name: str,
        device_id: str,
        sensor_id: str,
        codec_id: str,
        interval_seconds: int,
        stale_after_seconds: int,
        temp_min_c: float,
        temp_max_c: float,
        activation_code_id: str | None,
        mode: FollowMeMode,
        enabled: bool,
        fallback_code_id: str | None = None,
        remote_id: str | None = None,
    ) -> None:
        self.id = _identifier(id)
        self.name = _name(name, key="errors.follow_me.name")
        self.device_id = _identifier(device_id)
        self.sensor_id = _identifier(sensor_id)
        self.codec_id = _identifier(codec_id)
        if type_of(interval_seconds) is not int or interval_seconds < 60 or interval_seconds > 600:
            raise _fail("errors.follow_me.interval", "Interval must be between 1 and 10 minutes")
        self.interval_seconds = interval_seconds
        if type_of(stale_after_seconds) is not int or stale_after_seconds < 1:
            raise _fail("errors.follow_me.stale", "Stale threshold must be positive")
        self.stale_after_seconds = stale_after_seconds
        if (
            isinstance(temp_min_c, bool)
            or isinstance(temp_max_c, bool)
            or not isinstance(temp_min_c, (int, float))
            or not isinstance(temp_max_c, (int, float))
            or float(temp_min_c) >= float(temp_max_c)
        ):
            raise _fail("errors.follow_me.range", "Temperature range is invalid")
        self.temp_min_c = float(temp_min_c)
        self.temp_max_c = float(temp_max_c)
        self.activation_code_id = (
            None if activation_code_id is None else _identifier(activation_code_id)
        )
        if mode not in _MODES:
            raise _fail("errors.follow_me.mode", "Unknown Follow Me mode")
        self.mode: FollowMeMode = mode
        if type_of(enabled) is not bool:
            raise _fail("errors.follow_me.enabled", "Enabled must be true or false")
        self.enabled = enabled
        self.fallback_code_id = None if fallback_code_id is None else _identifier(fallback_code_id)
        self.remote_id = None if remote_id is None else _identifier(remote_id)


class Event:
    def __init__(
        self,
        *,
        id: str,
        logged_at: datetime,
        level: EventLevel,
        category: str,
        message: str,
        data: Mapping[str, object],
    ) -> None:
        self.id = _identifier(id)
        self.logged_at = _aware(logged_at, key="errors.timestamp")
        if level not in _LEVELS:
            raise _fail("errors.event.level", "Unknown event level")
        self.level: EventLevel = level
        self.category = _name(category, key="errors.event.category")
        self.message = _name(message, key="errors.event.message")
        self.data = _copy_map(data)


def _step_params(step_type: str, params: Mapping[str, object]) -> dict[str, object]:
    if step_type == "send_code_name":
        if set(params) != {"remote_id", "name"}:
            raise _fail("errors.step.params", "Step parameters do not match the step type")
        return {
            "remote_id": _step_reference(params["remote_id"]),
            "name": _step_reference(params["name"]),
        }
    if step_type == "climate_temp":
        if set(params) != {"remote_id", "temperature_c"}:
            raise _fail("errors.step.params", "Step parameters do not match the step type")
        temperature = params["temperature_c"]
        if type_of(temperature) is not int:
            raise _fail(
                "errors.step.params", "The temperature must be a whole number from 17 to 30"
            )
        # An earlier form offered 16. Midea cannot send it, and refusing the row
        # on read blanks the whole routines screen. 17 is the nearest degree that
        # can actually go out.
        if temperature == 16:
            temperature = 17
        if temperature not in _TEMPERATURES:
            raise _fail(
                "errors.step.params", "The temperature must be a whole number from 17 to 30"
            )
        return {"remote_id": _step_reference(params["remote_id"]), "temperature_c": temperature}
    if step_type == "climate_step":
        if set(params) != {"remote_id", "delta_c"}:
            raise _fail("errors.step.params", "Step parameters do not match the step type")
        delta = params["delta_c"]
        if type_of(delta) is not int or delta == 0 or not -1 <= delta <= 1:
            raise _fail("errors.step.params", "A climate step moves by one degree at a time")
        return {"remote_id": _step_reference(params["remote_id"]), "delta_c": delta}
    field = _STEP_FIELDS[step_type]
    if set(params) != {field}:
        raise _fail("errors.step.params", "Step parameters do not match the step type")
    value = params[field]
    if field == "seconds":
        if type_of(value) is not int or value < 1:
            raise _fail("errors.step.params", "Wait duration must be a positive number of seconds")
        return {field: value}
    return {field: _step_reference(value)}


def _step_reference(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail("errors.step.params", "Step reference is required")
    return value.strip()
