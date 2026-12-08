import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.adapters.storage import Database
from app.domain.clock import Clock, SystemClock
from app.domain.drivers import DeviceDriver
from app.domain.errors import (
    CodeNotFound,
    DeviceNotFound,
    ImportTooLarge,
    LearnCancelled,
    LearnTimeout,
    RemoteNotFound,
    SensorNotFound,
    ValidationError,
)
from app.domain.records import Code, Device, FollowMeProfile, Remote
from app.ir.frames import IrFrameError, decode_pulses, frame_from_hex, frame_to_hex
from app.runtime import EventHub
from app.services.codecs import is_midea_active_frame
from app.services.gate import DeviceGate
from app.services.midea import NIBBLE_TEMP as _NIBBLE_TEMP
from app.services.midea import midea_bytes, midea_fan_level, with_midea_fan, with_midea_temp

MAX_IMPORT_CODES = 200
# The range comes from the protocol table: Midea has no code below 17 or above 30.
MIN_TEMP_C = min(_NIBBLE_TEMP.values())
MAX_TEMP_C = max(_NIBBLE_TEMP.values())
logger = logging.getLogger("irhub.remotes")

# A Midea fan or mode button is an "active" frame, but it does not switch the AC
# on. Re-arming Follow Me after one of them would send the activation frame again
# and knock the fan back to its lowest step.
_SETTING_PREFIXES = ("target", "temp", "clima", "fan-", "ifeel")
_SETTING_NAMES = frozenset({"up", "down", "off", "spento", "swing"})
_POWER_NAMES = frozenset({"power", "on", "accendi", "accensione"})
_OFF_NAMES = frozenset({"off", "spento", "spegni", "spegnimento", "power-off", "poweroff"})


def _turns_the_ac_on(code: Code, packet: bytes) -> bool:
    """True only for a button that can switch the air conditioner on."""
    name = code.name.strip().lower()
    if name in _POWER_NAMES:
        return True
    if name in _SETTING_NAMES or name.startswith(_SETTING_PREFIXES):
        return False
    return is_midea_active_frame(packet)


def _turns_the_ac_off(code: Code) -> bool:
    """True for the learned button that switches the air conditioner off."""
    return code.name.strip().lower() in _OFF_NAMES


@dataclass(frozen=True, slots=True)
class ImportedCode:
    name: str
    frame_hex: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class ClonedRemote:
    remote: Remote
    follow_profile_id: str | None


class RemoteService:
    """Remotes, learned codes, and exclusive infrared send/learn."""

    def __init__(
        self,
        *,
        database: Database,
        driver: DeviceDriver,
        gate: DeviceGate,
        clock: Clock | None = None,
        events: EventHub | None = None,
    ) -> None:
        self._database = database
        self._driver = driver
        self._gate = gate
        self._clock = clock if clock is not None else SystemClock()
        self._events = events
        self._on_power: Callable[[str], None] | None = None
        self._on_power_off: Callable[[str], None] | None = None

    def list_remotes(self, device_id: str) -> list[Remote]:
        self._require_device(device_id)
        return self._database.list_remotes(device_id)

    def add_remote(
        self,
        device_id: str,
        *,
        name: str,
        icon: str = "remote",
        brand: str = "midea",
    ) -> Remote:
        self._require_device(device_id)
        remote = Remote(
            id=uuid4().hex,
            device_id=device_id,
            name=name,
            icon=icon,
            sort_order=len(self._database.list_remotes(device_id)),
            brand=brand,
        )
        self._database.add_remote(remote)
        return remote

    def update_remote(
        self,
        remote_id: str,
        *,
        name: str | None = None,
        sensor_id: str | None = None,
        clear_sensor: bool = False,
        target_c: int | None = None,
        fan_level: str | None = None,
        power: str | None = None,
        brand: str | None = None,
    ) -> Remote:
        current = self._require_remote(remote_id)
        if sensor_id is not None and self._database.get_sensor(sensor_id) is None:
            raise SensorNotFound()
        next_sensor = None if clear_sensor else current.sensor_id
        if sensor_id is not None and not clear_sensor:
            next_sensor = sensor_id
        updated = Remote(
            id=current.id,
            device_id=current.device_id,
            name=current.name if name is None else name,
            icon=current.icon,
            sort_order=current.sort_order,
            sensor_id=next_sensor,
            target_c=current.target_c if target_c is None else target_c,
            fan_level=current.fan_level if fan_level is None else fan_level,
            power=current.power if power is None else power,
            brand=current.brand if brand is None else brand,
        )
        self._database.update_remote(updated)
        return updated

    def delete_remote(self, remote_id: str) -> None:
        self._require_remote(remote_id)
        for profile in self._database.list_profiles():
            if profile.remote_id == remote_id:
                self._database.delete_profile(profile.id)
        self._database.delete_remote(remote_id)

    def clone_remote(
        self,
        remote_id: str,
        *,
        name: str,
        device_id: str,
        sensor_id: str,
    ) -> ClonedRemote:
        """Copy one climate onto another Broadlink, including a Follow Me profile left off."""
        source = self._require_remote(remote_id)
        self._require_device(device_id)
        if self._database.get_sensor(sensor_id) is None:
            raise SensorNotFound()
        cloned = Remote(
            id=uuid4().hex,
            device_id=device_id,
            name=name,
            icon=source.icon,
            sort_order=len(self._database.list_remotes(device_id)),
            sensor_id=sensor_id,
            target_c=source.target_c,
            fan_level=source.fan_level,
            brand=source.brand,
        )
        profile = self._profile_for_remote(source)
        if profile is not None and self._database.get_codec(profile.codec_id) is None:
            raise ValidationError("errors.codec.missing", "The codec does not exist")
        codes = self._database.list_codes(source.id)
        self._database.add_remote(cloned)
        copied = {code.id: self._copy_code(cloned.id, code).id for code in codes}
        follow_id = None if profile is None else self._copy_profile(profile, cloned, copied)
        return ClonedRemote(remote=cloned, follow_profile_id=follow_id)

    def list_codes(self, remote_id: str) -> list[Code]:
        self._require_remote(remote_id)
        return self._database.list_codes(remote_id)

    def learn(self, remote_id: str, *, name: str, timeout: float = 30) -> Code:
        remote = self._require_remote(remote_id)
        device = self._require_device(remote.device_id)
        self._gate.acquire(device.mac)
        try:
            self._emit(
                {"type": "learn.started", "remote_id": remote.id, "timeout_seconds": timeout}
            )
            try:
                self._driver.prepare(device.ip, device.mac, device.devtype)
                self._driver.connect(device.mac)
                frame = self._driver.learn(device.mac, timeout)
            except LearnTimeout:
                self._emit({"type": "learn.timeout", "level": "WARNING", "remote_id": remote.id})
                raise
            except LearnCancelled:
                self._emit({"type": "learn.cancelled", "remote_id": remote.id})
                raise
            code = self._store_code(remote.id, name=name, frame=frame, label=None)
            self._emit(
                {
                    "type": "learn.captured",
                    "remote_id": remote.id,
                    "code_id": code.id,
                    "name": code.name,
                }
            )
            return code
        finally:
            self._gate.release(device.mac)

    def cancel_learn(self, remote_id: str) -> None:
        remote = self._require_remote(remote_id)
        device = self._require_device(remote.device_id)
        self._driver.cancel_learn(device.mac)

    def send_code(self, code_id: str) -> None:
        code = self._require_code(code_id)
        remote = self._require_remote(code.remote_id)
        self._send_code(code, remote)

    def send_code_by_name(self, remote_id: str, name: str) -> None:
        """Send the newest code with this name, so a relearned button keeps working."""
        remote = self._require_remote(remote_id)
        wanted = name.strip()
        matches = [code for code in self._database.list_codes(remote.id) if code.name == wanted]
        if not matches:
            raise CodeNotFound()
        self._send_code(matches[-1], remote)

    def send_midea_temperature(self, remote_id: str, temperature_c: int) -> None:
        """Send the remote's Midea command with another target temperature.

        The fan speed comes from the remote's saved choice, never from whichever learned
        button happened to be newest: temperature and fan travel in the same frame.
        """
        remote = self._require_remote(remote_id)
        if remote.brand != "midea":
            raise ValidationError(
                "errors.routine.no_midea",
                "This air conditioner has no known command layout, "
                "so a temperature cannot be composed",
            )
        source = self._midea_source(remote.id)
        try:
            frame = with_midea_fan(with_midea_temp(source, temperature_c), remote.fan_level)
        except IrFrameError as err:
            raise ValidationError("errors.code.frame", "IR frame is invalid") from err
        device = self._require_device(remote.device_id)
        try:
            self._send(device, frame)
        except Exception:
            self._emit(
                {
                    "type": "send.failed",
                    "level": "ERROR",
                    "device_id": device.id,
                    "remote_id": remote.id,
                    "name": f"clima {temperature_c}",
                }
            )
            raise
        self._emit(
            {
                "type": "send.ok",
                "device_id": device.id,
                "remote_id": remote.id,
                "name": f"clima {temperature_c}",
                "temperature_c": temperature_c,
            }
        )
        # Record where the air conditioner is now, so the Clima screen reads it back and
        # the next relative step starts from the truth instead of the learned button.
        self.update_remote(remote.id, target_c=temperature_c, power="on")
        # Setting a temperature is not a power on: Follow Me keeps sending only
        # its silent frame instead of restarting with the activation beep.

    def step_midea_temperature(self, remote_id: str, delta_c: int) -> int:
        """Move the target by one degree from where it is now, and say where it landed.

        The learned "up"/"down" buttons are absolute frames: the one captured at 23 has
        23 baked into its bits, so sending it makes 21 become 23. A routine that says
        "one degree up" has to start from the current target instead.
        """
        remote = self._require_remote(remote_id)
        if delta_c == 0:
            raise ValidationError("errors.code.step", "A temperature step cannot be zero")
        target = min(MAX_TEMP_C, max(MIN_TEMP_C, remote.target_c + delta_c))
        # Sending already saves the target, so the Clima screen and the next step agree.
        self.send_midea_temperature(remote.id, target)
        return target

    def _midea_source(self, remote_id: str) -> bytes:
        for code in reversed(self._database.list_codes(remote_id)):
            packet = frame_from_hex(code.frame_hex)
            if is_midea_active_frame(packet):
                return packet
        raise ValidationError(
            "errors.routine.no_midea",
            "This remote has no Midea command that turns the air conditioner on",
        )

    def _send_code(self, code: Code, remote: Remote) -> None:
        device = self._require_device(remote.device_id)
        packet = frame_from_hex(code.frame_hex)
        # A learned fan button was captured at whatever temperature the AC had then, so
        # sending it raw would also move the degrees. Keep the temperature where it is
        # and take only the fan speed from the button.
        # The power button is the other way around: it was captured as a whole snapshot
        # (21 degrees, whatever fan the physical remote had). Turning the AC on must
        # use the temperature and fan saved on the climate screen instead.
        fan_only = self._is_fan_button(code)
        # Only Midea/Arca has a known layout. Another brand sends the learned command whole.
        rewrites_bits = remote.brand == "midea"
        if rewrites_bits and fan_only:
            desired = self._fan_button_frame(remote, packet)
        elif rewrites_bits and self._is_power_button(code):
            desired = self._power_on_frame(remote, packet)
        else:
            desired = packet
        applied_saved_state = desired is not packet
        try:
            self._send(device, desired)
        except Exception:
            self._emit(
                {
                    "type": "send.failed",
                    "level": "ERROR",
                    "device_id": device.id,
                    "remote_id": remote.id,
                    "code_id": code.id,
                    "name": code.name,
                }
            )
            raise
        self._emit(
            {
                "type": "send.ok",
                "device_id": device.id,
                "remote_id": remote.id,
                "code_id": code.id,
                "name": code.name,
            }
        )
        # A learned frame that sets a temperature says where the air conditioner is now:
        # keep the saved target in step, so the Clima screen never shows a stale number.
        # A fan button carries the current target already, so it changes nothing.
        # Power-on already sent the saved target, so the learned 21 must not replace it.
        if not fan_only and not applied_saved_state:
            values = midea_bytes(packet)
            if values is not None and is_midea_active_frame(packet):
                temperature = _NIBBLE_TEMP.get(values[4] >> 4)
                if temperature is not None:
                    self.update_remote(remote.id, target_c=temperature)
        # A fan button says which speed the AC now runs at, so the Clima screen and the
        # next temperature send both follow the button the user pressed.
        if fan_only:
            level = midea_fan_level(packet)
            if level is not None:
                self.update_remote(remote.id, fan_level=level)
        if _turns_the_ac_off(code):
            self.update_remote(remote.id, power="off")
            self._notify_power_off(remote.id)
        elif _turns_the_ac_on(code, packet):
            self.update_remote(remote.id, power="on")
            self._notify_power(remote.id)

    def _power_on_frame(self, remote: Remote, packet: bytes) -> bytes:
        """The learned power-on frame with the climate screen's temperature and fan.

        The button was captured at one moment (for example 21 degrees and fan 1).
        The screen is the state the user actually wants: 20 degrees and fan 3.
        A frame that is not a Midea power-on command is sent exactly as learned.
        """
        values = midea_bytes(packet)
        if values is None or not is_midea_active_frame(packet):
            return packet
        if _NIBBLE_TEMP.get(values[4] >> 4) is None:
            return packet
        try:
            tuned = with_midea_temp(packet, remote.target_c)
            return with_midea_fan(tuned, remote.fan_level)
        except IrFrameError:
            return packet

    @staticmethod
    def _is_power_button(code: Code) -> bool:
        return code.name.strip().lower() in _POWER_NAMES

    def _fan_button_frame(self, remote: Remote, packet: bytes) -> bytes:
        """A fan button's frame with the remote's current temperature written in.

        The learned button has the temperature of the moment it was captured: without
        this, choosing fan 2 while the AC is at 25 would also send 21 degrees.
        """
        values = midea_bytes(packet)
        if values is None or not is_midea_active_frame(packet):
            return packet
        # A fan frame with no readable temperature is left exactly as learned.
        if _NIBBLE_TEMP.get(values[4] >> 4) is None:
            return packet
        try:
            return with_midea_temp(packet, remote.target_c)
        except IrFrameError:
            return packet

    @staticmethod
    def _is_fan_button(code: Code) -> bool:
        return code.name.strip().lower().startswith("fan-")

    def send_raw(
        self,
        device_id: str,
        frame_hex: str,
        *,
        remote_id: str | None = None,
        name: str | None = None,
    ) -> None:
        device = self._require_device(device_id)
        remote = self._remote_on_device(remote_id, device.id) if remote_id else None
        packet = _packet(frame_hex)
        label = name.strip() if isinstance(name, str) and name.strip() else "segnale"
        try:
            self._send(device, packet)
        except Exception:
            self._emit(self._send_event("send.failed", device.id, remote, label, failed=True))
            raise
        self._emit(self._send_event("send.ok", device.id, remote, label, failed=False))
        # The climate arrows send a power-on frame. Remember that the unit is on,
        # but do not re-arm Follow Me: that would beep and reset the fan.
        if remote is not None and is_midea_active_frame(packet):
            self.update_remote(remote.id, power="on")

    def _remote_on_device(self, remote_id: str, device_id: str) -> Remote:
        remote = self._require_remote(remote_id)
        if remote.device_id != device_id:
            raise ValidationError(
                "errors.remote.device",
                "The remote does not belong to this device",
            )
        return remote

    @staticmethod
    def _send_event(
        kind: str,
        device_id: str,
        remote: Remote | None,
        name: str,
        *,
        failed: bool,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {"type": kind, "device_id": device_id, "name": name}
        if remote is not None:
            event["remote_id"] = remote.id
        if failed:
            event["level"] = "ERROR"
        return event

    def _notify_power(self, remote_id: str) -> None:
        if self._on_power is None:
            return
        try:
            self._on_power(remote_id)
        except Exception:
            logger.exception("Follow Me reactivation after power failed")

    def _notify_power_off(self, remote_id: str) -> None:
        if self._on_power_off is None:
            return
        try:
            self._on_power_off(remote_id)
        except Exception:
            logger.exception("Follow Me pause after power off failed")

    def send_frame(self, device_id: str, frame: bytes) -> None:
        self._send(self._require_device(device_id), frame)

    def set_on_power(self, callback: Callable[[str], None]) -> None:
        self._on_power = callback

    def set_on_power_off(self, callback: Callable[[str], None]) -> None:
        self._on_power_off = callback

    def delete_code(self, code_id: str) -> None:
        self._require_code(code_id)
        self._database.delete_code(code_id)

    def export_codes(self, remote_id: str) -> list[Code]:
        return self.list_codes(remote_id)

    def import_codes(self, remote_id: str, codes: Sequence[ImportedCode]) -> list[Code]:
        self._require_remote(remote_id)
        if len(codes) > MAX_IMPORT_CODES:
            raise ImportTooLarge()
        prepared = [(_packet(item.frame_hex), item) for item in codes]
        return [
            self._store_code(remote_id, name=item.name, frame=frame, label=item.label)
            for frame, item in prepared
        ]

    def _send(self, device: Device, frame: bytes) -> None:
        self._gate.acquire(device.mac)
        try:
            self._driver.prepare(device.ip, device.mac, device.devtype)
            self._driver.connect(device.mac)
            self._driver.send(device.mac, frame)
        finally:
            self._gate.release(device.mac)

    def _profile_for_remote(self, remote: Remote) -> FollowMeProfile | None:
        """The Follow Me profile that drives this conditioner."""
        owned = [
            profile for profile in self._database.list_profiles() if profile.remote_id == remote.id
        ]
        if owned:
            enabled = [profile for profile in owned if profile.enabled]
            return enabled[0] if enabled else owned[0]
        if remote.sensor_id is None:
            return None
        matches = [
            profile
            for profile in self._database.list_profiles()
            if profile.device_id == remote.device_id and profile.sensor_id == remote.sensor_id
        ]
        if not matches:
            return None
        enabled = [profile for profile in matches if profile.enabled]
        if enabled:
            return enabled[0]
        code_ids = {code.id for code in self._database.list_codes(remote.id)}
        linked = [
            profile
            for profile in matches
            if profile.activation_code_id in code_ids or profile.fallback_code_id in code_ids
        ]
        return linked[0] if linked else matches[0]

    def _copy_code(self, remote_id: str, source: Code) -> Code:
        frame = _packet(source.frame_hex)
        code = Code(
            id=uuid4().hex,
            remote_id=remote_id,
            name=source.name,
            frame_hex=frame_to_hex(frame),
            pulses_us=tuple(decode_pulses(frame)),
            label=source.label,
            created_at=source.created_at,
        )
        self._database.add_code(code)
        return code

    def _copy_profile(
        self,
        profile: FollowMeProfile,
        remote: Remote,
        codes: dict[str, str],
    ) -> str:
        follow_id = uuid4().hex
        self._database.add_profile(
            FollowMeProfile(
                id=follow_id,
                name=f"Segui {remote.name}",
                device_id=remote.device_id,
                sensor_id=remote.sensor_id or profile.sensor_id,
                codec_id=profile.codec_id,
                interval_seconds=profile.interval_seconds,
                stale_after_seconds=profile.stale_after_seconds,
                temp_min_c=profile.temp_min_c,
                temp_max_c=profile.temp_max_c,
                activation_code_id=_mapped_code(profile.activation_code_id, codes),
                mode=profile.mode,
                enabled=False,
                fallback_code_id=_mapped_code(profile.fallback_code_id, codes),
                remote_id=remote.id,
            )
        )
        return follow_id

    def _store_code(self, remote_id: str, *, name: str, frame: bytes, label: str | None) -> Code:
        code = Code(
            id=uuid4().hex,
            remote_id=remote_id,
            name=name,
            frame_hex=frame_to_hex(frame),
            pulses_us=tuple(decode_pulses(frame)),
            label=label,
            created_at=self._clock.now(),
        )
        self._database.add_code(code)
        return code

    def _require_device(self, device_id: str) -> Device:
        device = self._database.get_device(device_id)
        if device is None:
            raise DeviceNotFound()
        return device

    def _require_remote(self, remote_id: str) -> Remote:
        remote = self._database.get_remote(remote_id)
        if remote is None:
            raise RemoteNotFound()
        return remote

    def _require_code(self, code_id: str) -> Code:
        code = self._database.get_code(code_id)
        if code is None:
            raise CodeNotFound()
        return code

    def _emit(self, event: dict[str, Any]) -> None:
        if self._events is not None:
            self._events.publish(event)


def _mapped_code(code_id: str | None, codes: dict[str, str]) -> str | None:
    if code_id is None:
        return None
    return codes.get(code_id)


def _packet(frame_hex: str) -> bytes:
    try:
        return frame_from_hex(frame_hex)
    except IrFrameError as err:
        raise ValidationError("errors.code.frame", "IR frame is invalid") from err
