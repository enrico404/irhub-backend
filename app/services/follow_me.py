from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import (
    DeviceNotFound,
    FollowMeConflict,
    RemoteNotFound,
    SensorNotFound,
    ValidationError,
)
from app.domain.records import Codec, CodecType, FollowMeMode, FollowMeProfile, Remote
from app.ir.frames import frame_from_hex
from app.runtime import EventHub
from app.services.codecs import (
    LookupTableCodec,
    MideaFollowMeCodec,
    codec_for,
)

FollowMeState = Literal["disabled", "running", "degraded", "error"]
FollowMeHealth = Literal["off", "ok", "waiting", "problem"]
RATE_LIMIT = timedelta(seconds=20)


@dataclass
class FollowMeStatus:
    profile_id: str
    state: FollowMeState
    detail: str | None = None
    health: FollowMeHealth = "off"
    sensor_c: float | None = None
    reported_c: float | None = None
    sent_at: str | None = None
    activated_at: str | None = None


@dataclass
class _Runtime:
    last_temperature_at: datetime | None = None
    last_frame_at: datetime | None = None
    activation_sent: bool = False
    fallback_sent: bool = False
    state: FollowMeState = "disabled"
    detail: str | None = None
    sensor_c: float | None = None
    reported_c: float | None = None
    sent_at: datetime | None = None
    activated_at: datetime | None = None
    quiet: bool = False


class FollowMeEngine:
    """Send a temperature frame so the air conditioner follows the room sensor."""

    def __init__(
        self,
        *,
        database: Database,
        send: Callable[[str, bytes], None],
        clock: Clock,
        events: EventHub | None = None,
    ) -> None:
        self._database = database
        self._send = send
        self._clock = clock
        self._events = events
        self._runtime: dict[str, _Runtime] = {}
        self.planned: list[tuple[str, bytes]] = []

    def add_codec(self, *, name: str, type: CodecType, config: Mapping[str, object]) -> Codec:
        codec = Codec(id=uuid4().hex, name=name, type=type, config=config)
        codec_for(codec)
        self._database.add_codec(codec)
        return codec

    def add_profile(
        self,
        *,
        name: str,
        device_id: str,
        sensor_id: str,
        codec_id: str,
        interval_seconds: int = 60,
        stale_after_seconds: int = 900,
        temp_min_c: float = -10,
        temp_max_c: float = 50,
        activation_code_id: str | None = None,
        mode: FollowMeMode = "dry_run",
        enabled: bool = False,
        fallback_code_id: str | None = None,
        remote_id: str | None = None,
    ) -> FollowMeProfile:
        if self._database.get_device(device_id) is None:
            raise DeviceNotFound()
        if remote_id is not None:
            remote = self._database.get_remote(remote_id)
            if remote is None or remote.device_id != device_id:
                raise RemoteNotFound()
            if remote.sensor_id is not None:
                sensor_id = remote.sensor_id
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
            remote_id=remote_id,
        )
        if enabled:
            self._ensure_only_profile(profile)
        self._database.add_profile(profile)
        if enabled:
            return self.set_enabled(profile.id, True)
        return profile

    def delete_profile(self, profile_id: str) -> None:
        self._require(profile_id)
        self._database.delete_profile(profile_id)
        self._runtime.pop(profile_id, None)

    def list_profiles(self) -> list[FollowMeProfile]:
        return self._database.list_profiles()

    def engage(self, profile_id: str) -> FollowMeProfile:
        """Turn this profile on for a schedule.

        The schedule already chose this room. Another profile left running on the
        same Broadlink steps aside, instead of failing after the temperature frame
        has gone out. A profile on the other Broadlink is left alone.
        """
        profile = self._require(profile_id)
        for other in self._database.list_profiles():
            if other.id != profile.id and other.device_id == profile.device_id and other.enabled:
                self.set_enabled(other.id, False)
        if profile.enabled:
            return self._require(profile.id)
        return self.set_enabled(profile.id, True)

    def set_enabled(self, profile_id: str, enabled: bool) -> FollowMeProfile:
        profile = self._require(profile_id)
        if enabled:
            self._ensure_only_profile(profile)
        self._database.update_profile_enabled(profile.id, enabled)
        runtime = self._runtime.setdefault(profile.id, _Runtime())
        if enabled:
            runtime.state = "running"
            runtime.detail = None
            runtime.quiet = False
        else:
            runtime.state = "disabled"
            runtime.activation_sent = False
            runtime.fallback_sent = False
            runtime.last_temperature_at = None
            runtime.detail = None
            runtime.quiet = False
        updated = self._require(profile.id)
        return updated

    def activate(self, profile_id: str, now: datetime | None = None) -> FollowMeStatus:
        profile = self._require(profile_id)
        if not profile.enabled:
            raise ValidationError("errors.follow_me.disabled", "Follow Me is off")
        runtime = self._runtime.setdefault(profile.id, _Runtime())
        runtime.quiet = False
        runtime.activation_sent = False
        runtime.last_temperature_at = None
        self._advance(profile, runtime, self._clock.now() if now is None else now)
        return self._status(profile.id, runtime)

    def power_on(
        self,
        device_id: str,
        now: datetime | None = None,
        *,
        remote_id: str | None = None,
    ) -> None:
        moment = self._clock.now() if now is None else now
        for profile in self._database.list_profiles():
            if profile.device_id != device_id or not profile.enabled:
                continue
            if remote_id is not None and not self._drives(profile, remote_id):
                continue
            self.activate(profile.id, moment)

    def power_off(self, device_id: str, *, remote_id: str | None = None) -> None:
        """Stop silent updates after this air conditioner is switched off.

        The profile stays armed. The next power-on sends the activation again.
        Another remote on the same Broadlink does not pause this one.
        """
        for profile in self._database.list_profiles():
            if profile.device_id != device_id or not profile.enabled:
                continue
            if remote_id is not None and not self._drives(profile, remote_id):
                continue
            runtime = self._runtime.setdefault(profile.id, _Runtime())
            if runtime.quiet:
                continue
            runtime.quiet = True
            runtime.detail = "quiet"
            self._note(profile, "follow.quiet")

    def status(self) -> list[FollowMeStatus]:
        live = {item.id for item in self._database.list_profiles()}
        for profile_id in list(self._runtime):
            if profile_id not in live:
                del self._runtime[profile_id]
        return [self._status(profile_id, runtime) for profile_id, runtime in self._runtime.items()]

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
        if runtime.quiet:
            runtime.detail = "quiet"
            return self._status(profile.id, runtime)
        try:
            self._advance(profile, runtime, now)
        except Exception as exc:
            runtime.state = "error"
            runtime.detail = str(exc)
        return self._status(profile.id, runtime)

    def _advance(self, profile: FollowMeProfile, runtime: _Runtime, now: datetime) -> None:
        remote = self._conditioner(profile)
        if profile.remote_id is not None and remote is not None and remote.sensor_id is None:
            self._mark(profile, runtime, "degraded", "stale")
            return
        if remote is not None and remote.sensor_id is not None:
            profile = self._follow_linked_sensor(profile, runtime, remote)
        codec = codec_for(_require_codec(self._database, profile.codec_id))
        if profile.activation_code_id and not runtime.activation_sent:
            if self._emit(profile, _code_frame(self._database, profile.activation_code_id), now):
                runtime.activation_sent = True
                runtime.activated_at = now
                runtime.detail = "activation"
                self._note(profile, "follow.activation")
            runtime.state = "running"
            return
        reading = self._database.latest_reading(profile.sensor_id)
        if reading is not None:
            runtime.sensor_c = reading.temperature_c
        if reading is None or now - reading.recorded_at > timedelta(
            seconds=profile.stale_after_seconds
        ):
            self._fallback(profile, runtime, now)
            self._mark(profile, runtime, "degraded", "stale")
            return
        if not profile.temp_min_c <= reading.temperature_c <= profile.temp_max_c:
            self._fallback(profile, runtime, now)
            self._mark(profile, runtime, "degraded", "range")
            return
        runtime.fallback_sent = False
        if isinstance(codec, MideaFollowMeCodec) and not runtime.activation_sent:
            chosen = codec.match(reading.temperature_c, activate=True)
            if chosen is None:
                self._mark(profile, runtime, "degraded", "codec")
                return
            reported, frame = chosen
            if self._emit(profile, frame, now):
                runtime.activation_sent = True
                runtime.activated_at = now
                runtime.last_temperature_at = now
                runtime.sent_at = now
                runtime.reported_c = reported
                runtime.state = "running"
                runtime.detail = None
                self._note(
                    profile,
                    "follow.activation",
                    temperature_c=reported,
                    sensor_c=reading.temperature_c,
                )
                self._note(
                    profile,
                    "follow.sent" if profile.mode == "live" else "follow.planned",
                    temperature_c=reported,
                    sensor_c=reading.temperature_c,
                )
            return
        # The beep above is the arming signal. Everything after it is the silent
        # update, repeated on the interval. It is infrared, so it goes out only
        # while the associated conditioner is stored as on. The in-memory pause
        # from power_off() does not survive a restart; the stored power does.
        if not self._silent_frame_allowed(profile):
            runtime.state = "running"
            runtime.detail = "quiet"
            return
        if runtime.detail == "quiet":
            runtime.detail = None
        if (
            runtime.last_temperature_at is not None
            and now - runtime.last_temperature_at < timedelta(seconds=profile.interval_seconds)
        ):
            return
        if isinstance(codec, (LookupTableCodec, MideaFollowMeCodec)):
            chosen = codec.match(reading.temperature_c)
        else:
            synthetic = codec.frame_for(reading.temperature_c)
            chosen = None if synthetic is None else (reading.temperature_c, synthetic)
        if chosen is None:
            self._mark(profile, runtime, "degraded", "codec")
            return
        reported, frame = chosen
        if self._emit(profile, frame, now):
            runtime.last_temperature_at = now
            runtime.sent_at = now
            runtime.reported_c = reported
            runtime.state = "running"
            runtime.detail = None
            self._note(
                profile,
                "follow.sent" if profile.mode == "live" else "follow.planned",
                temperature_c=reported,
                sensor_c=reading.temperature_c,
            )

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

    def _mark(
        self,
        profile: FollowMeProfile,
        runtime: _Runtime,
        state: FollowMeState,
        detail: str,
    ) -> None:
        changed = runtime.state != state or runtime.detail != detail
        runtime.state = state
        runtime.detail = detail
        if changed:
            self._note(profile, f"follow.{detail}")

    def _note(self, profile: FollowMeProfile, kind: str, **data: Any) -> None:
        if self._events is None:
            return
        event: dict[str, Any] = {
            "type": kind,
            "device_id": profile.device_id,
            "profile_id": profile.id,
            "sensor_id": profile.sensor_id,
            **data,
        }
        remote_id = self._climate_remote_id(profile)
        if remote_id is not None:
            event["remote_id"] = remote_id
        self._events.publish(event)

    def _follow_linked_sensor(
        self,
        profile: FollowMeProfile,
        runtime: _Runtime,
        remote: Remote | None,
    ) -> FollowMeProfile:
        """Send the temperature of the sensor attached to this conditioner.

        Segui remembers which climate it drives. The silent frame then follows
        that climate's sensor, including after the climate is renamed or the
        sensor is swapped.
        """
        if remote is None or remote.sensor_id is None:
            return profile
        if profile.remote_id == remote.id and profile.sensor_id == remote.sensor_id:
            return profile
        self._database.update_profile_sensor(profile.id, remote.sensor_id, remote_id=remote.id)
        if profile.sensor_id != remote.sensor_id:
            runtime.last_temperature_at = None
        return self._require(profile.id)

    def _silent_frame_allowed(self, profile: FollowMeProfile) -> bool:
        """True when a silent temperature frame may be sent to this conditioner."""
        remote = self._driven_remote(profile)
        if remote is None:
            return True
        return remote.power == "on"

    def _driven_remote(self, profile: FollowMeProfile) -> Remote | None:
        """The conditioner this profile drives, including one linked only by its sensor."""
        remote = self._conditioner(profile)
        if remote is not None:
            return remote
        remote_id = self._climate_remote_id(profile)
        if remote_id is None:
            return None
        found = self._database.get_remote(remote_id)
        if found is None or found.device_id != profile.device_id:
            return None
        return found

    def _conditioner(self, profile: FollowMeProfile) -> Remote | None:
        if profile.remote_id is not None:
            saved = self._database.get_remote(profile.remote_id)
            if saved is not None and saved.device_id == profile.device_id:
                return saved
        return self._infer_conditioner(profile)

    def _drives(self, profile: FollowMeProfile, remote_id: str) -> bool:
        remote = self._conditioner(profile)
        return remote is not None and remote.id == remote_id

    def _infer_conditioner(self, profile: FollowMeProfile) -> Remote | None:
        remotes = self._database.list_remotes(profile.device_id)
        for code_id in (profile.activation_code_id, profile.fallback_code_id):
            if code_id is None:
                continue
            code = self._database.get_code(code_id)
            if code is None:
                continue
            owner = next((remote for remote in remotes if remote.id == code.remote_id), None)
            if owner is not None:
                return owner
        named = [remote for remote in remotes if profile.name == f"Segui {remote.name}"]
        if len(named) == 1:
            return named[0]
        if len(remotes) == 1 and remotes[0].sensor_id is not None:
            return remotes[0]
        return None

    def _climate_remote_id(self, profile: FollowMeProfile) -> str | None:
        """The climate command this Follow Me profile is driving, when one is linked."""
        if profile.remote_id is not None:
            saved = self._database.get_remote(profile.remote_id)
            if saved is not None and saved.device_id == profile.device_id:
                return saved.id
        matches = [
            remote
            for remote in self._database.list_remotes(profile.device_id)
            if remote.sensor_id == profile.sensor_id
        ]
        return matches[0].id if matches else None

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
        return FollowMeStatus(
            profile_id=profile_id,
            state=runtime.state,
            detail=runtime.detail,
            health=_health(runtime),
            sensor_c=runtime.sensor_c,
            reported_c=runtime.reported_c,
            sent_at=None if runtime.sent_at is None else runtime.sent_at.isoformat(),
            activated_at=None if runtime.activated_at is None else runtime.activated_at.isoformat(),
        )


def _health(runtime: _Runtime) -> FollowMeHealth:
    if runtime.quiet or runtime.detail == "quiet" or runtime.state == "disabled":
        return "off"
    if runtime.state in {"error", "degraded"}:
        return "problem"
    if runtime.last_temperature_at is None:
        return "waiting"
    return "ok"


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
