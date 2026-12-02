from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import (
    DeviceNotFound,
    FollowMeConflict,
    SensorNotFound,
    ValidationError,
)
from app.domain.records import Codec, CodecType, FollowMeMode, FollowMeProfile
from app.ir.frames import frame_from_hex
from app.services.codecs import LookupTableCodec, SyntheticProtocolCodec, codec_for

FollowMeState = Literal["disabled", "running", "degraded", "error"]
RATE_LIMIT = timedelta(seconds=20)


@dataclass
class FollowMeStatus:
    profile_id: str
    state: FollowMeState
    detail: str | None = None


@dataclass
class _Runtime:
    last_temperature_at: datetime | None = None
    last_frame_at: datetime | None = None
    activation_sent: bool = False
    fallback_sent: bool = False
    state: FollowMeState = "disabled"
    detail: str | None = None


class FollowMeEngine:
    """Send a temperature frame so the air conditioner follows the room sensor."""

    def __init__(
        self,
        *,
        database: Database,
        send: Callable[[str, bytes], None],
        clock: Clock,
    ) -> None:
        self._database = database
        self._send = send
        self._clock = clock
        self._runtime: dict[str, _Runtime] = {}
        self.planned: list[tuple[str, bytes]] = []

    def add_codec(self, *, name: str, type: CodecType, config: Mapping[str, object]) -> Codec:
        codec = Codec(id=uuid4().hex, name=name, type=type, config=config)
        if codec.type == "lookup_table":
            LookupTableCodec(codec.config)
        else:
            SyntheticProtocolCodec(codec.config)
        self._database.add_codec(codec)
        return codec

    def add_profile(
        self,
        *,
        name: str,
        device_id: str,
        sensor_id: str,
        codec_id: str,
        interval_seconds: int = 180,
        stale_after_seconds: int = 900,
        temp_min_c: float = -10,
        temp_max_c: float = 50,
        activation_code_id: str | None = None,
        mode: FollowMeMode = "dry_run",
        enabled: bool = False,
        fallback_code_id: str | None = None,
    ) -> FollowMeProfile:
        if self._database.get_device(device_id) is None:
            raise DeviceNotFound()
        if self._database.get_sensor(sensor_id) is None:
            raise SensorNotFound()
        if self._database.get_codec(codec_id) is None:
            raise ValidationError("errors.codec.missing", "The codec does not exist")
        profile = FollowMeProfile(
            id=uuid4().hex,
            name=name,
            device_id=device_id,
            sensor_id=sensor_id,
            codec_id=codec_id,
            interval_seconds=interval_seconds,
            stale_after_seconds=stale_after_seconds,
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            activation_code_id=activation_code_id,
            mode=mode,
            enabled=False,
            fallback_code_id=fallback_code_id,
        )
        self._database.add_profile(profile)
        if enabled:
            return self.set_enabled(profile.id, True)
        return profile

    def list_profiles(self) -> list[FollowMeProfile]:
        return self._database.list_profiles()

    def set_enabled(self, profile_id: str, enabled: bool) -> FollowMeProfile:
        profile = self._require(profile_id)
        if enabled:
            self._ensure_only_profile(profile)
        self._database.update_profile_enabled(profile.id, enabled)
        runtime = self._runtime.setdefault(profile.id, _Runtime())
        if not enabled:
            runtime.state = "disabled"
            runtime.activation_sent = False
            runtime.detail = None
        updated = self._require(profile.id)
        return updated

    def status(self) -> list[FollowMeStatus]:
        return [
            FollowMeStatus(profile_id=profile_id, state=runtime.state, detail=runtime.detail)
            for profile_id, runtime in self._runtime.items()
        ]

    def tick(self, now: datetime | None = None) -> list[FollowMeStatus]:
        moment = self._clock.now() if now is None else now
        statuses: list[FollowMeStatus] = []
        for profile in self._database.list_profiles():
            statuses.append(self._tick_profile(profile, moment))
        return statuses

    def _tick_profile(self, profile: FollowMeProfile, now: datetime) -> FollowMeStatus:
        runtime = self._runtime.setdefault(profile.id, _Runtime())
        if not profile.enabled:
            runtime.state = "disabled"
            runtime.detail = None
            return self._status(profile.id, runtime)
        try:
            self._advance(profile, runtime, now)
        except Exception as exc:
            runtime.state = "error"
            runtime.detail = str(exc)
        return self._status(profile.id, runtime)

    def _advance(self, profile: FollowMeProfile, runtime: _Runtime, now: datetime) -> None:
        if profile.activation_code_id and not runtime.activation_sent:
            if self._emit(profile, _code_frame(self._database, profile.activation_code_id), now):
                runtime.activation_sent = True
                runtime.detail = "activation"
            runtime.state = "running"
            return
        reading = self._database.latest_reading(profile.sensor_id)
        if reading is None or now - reading.recorded_at > timedelta(
            seconds=profile.stale_after_seconds
        ):
            self._fallback(profile, runtime, now)
            runtime.state = "degraded"
            runtime.detail = "stale"
            return
        if not profile.temp_min_c <= reading.temperature_c <= profile.temp_max_c:
            self._fallback(profile, runtime, now)
            runtime.state = "degraded"
            runtime.detail = "range"
            return
        runtime.fallback_sent = False
        if (
            runtime.last_temperature_at is not None
            and now - runtime.last_temperature_at < timedelta(seconds=profile.interval_seconds)
        ):
            return
        frame = codec_for(_require_codec(self._database, profile.codec_id)).frame_for(
            reading.temperature_c
        )
        if frame is None:
            runtime.state = "degraded"
            runtime.detail = "codec"
            return
        if self._emit(profile, frame, now):
            runtime.last_temperature_at = now
            runtime.state = "running"
            runtime.detail = None

    def _fallback(self, profile: FollowMeProfile, runtime: _Runtime, now: datetime) -> None:
        if runtime.fallback_sent or profile.fallback_code_id is None:
            runtime.fallback_sent = True
            return
        if self._emit(profile, _code_frame(self._database, profile.fallback_code_id), now):
            runtime.fallback_sent = True

    def _emit(self, profile: FollowMeProfile, frame: bytes, now: datetime) -> bool:
        runtime = self._runtime.setdefault(profile.id, _Runtime())
        if runtime.last_frame_at is not None and now - runtime.last_frame_at < RATE_LIMIT:
            return False
        runtime.last_frame_at = now
        self.planned.append((profile.device_id, frame))
        if profile.mode == "live":
            self._send(profile.device_id, frame)
        return True

    def _ensure_only_profile(self, profile: FollowMeProfile) -> None:
        for other in self._database.list_profiles():
            if other.id != profile.id and other.device_id == profile.device_id and other.enabled:
                raise FollowMeConflict()

    def _require(self, profile_id: str) -> FollowMeProfile:
        profile = self._database.get_profile(profile_id)
        if profile is None:
            raise ValidationError(
                "errors.follow_me.missing", "The Follow Me profile does not exist"
            )
        return profile

    def _status(self, profile_id: str, runtime: _Runtime) -> FollowMeStatus:
        return FollowMeStatus(profile_id=profile_id, state=runtime.state, detail=runtime.detail)


def _code_frame(database: Database, code_id: str) -> bytes:
    code = database.get_code(code_id)
    if code is None:
        raise ValidationError("errors.code.missing", "The infrared code does not exist")
    return frame_from_hex(code.frame_hex)


def _require_codec(database: Database, codec_id: str) -> Codec:
    codec = database.get_codec(codec_id)
    if codec is None:
        raise ValidationError("errors.codec.missing", "The codec does not exist")
    return codec
