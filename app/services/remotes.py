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
from app.domain.records import Code, Device, Remote
from app.ir.frames import IrFrameError, decode_pulses, frame_from_hex, frame_to_hex
from app.runtime import EventHub
from app.services.codecs import is_midea_active_frame
from app.services.gate import DeviceGate
from app.services.midea import with_midea_temp

MAX_IMPORT_CODES = 200
logger = logging.getLogger("irhub.remotes")

# A Midea fan or mode button is an "active" frame, but it does not switch the AC
# on. Re-arming Follow Me after one of them would send the activation frame again
# and knock the fan back to its lowest step.
_SETTING_PREFIXES = ("target", "temp", "clima", "fan-", "ifeel")
_SETTING_NAMES = frozenset({"up", "down", "off", "spento"})
_POWER_NAMES = frozenset({"power", "on", "accendi", "accensione"})


def _turns_the_ac_on(code: Code, packet: bytes) -> bool:
    """True only for a button that can switch the air conditioner on."""
    name = code.name.strip().lower()
    if name in _POWER_NAMES:
        return True
    if name in _SETTING_NAMES or name.startswith(_SETTING_PREFIXES):
        return False
    return is_midea_active_frame(packet)


@dataclass(frozen=True, slots=True)
class ImportedCode:
    name: str
    frame_hex: str
    label: str | None = None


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

    def list_remotes(self, device_id: str) -> list[Remote]:
        self._require_device(device_id)
        return self._database.list_remotes(device_id)

    def add_remote(self, device_id: str, *, name: str, icon: str = "remote") -> Remote:
        self._require_device(device_id)
        remote = Remote(
            id=uuid4().hex,
            device_id=device_id,
            name=name,
            icon=icon,
            sort_order=len(self._database.list_remotes(device_id)),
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
        )
        self._database.update_remote(updated)
        return updated

    def delete_remote(self, remote_id: str) -> None:
        self._require_remote(remote_id)
        self._database.delete_remote(remote_id)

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
        """Send the remote's Midea command with another target temperature."""
        remote = self._require_remote(remote_id)
        source = self._midea_source(remote.id)
        try:
            frame = with_midea_temp(source, temperature_c)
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
        # Setting a temperature is not a power on: Follow Me keeps sending only
        # its silent frame instead of restarting with the activation beep.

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
        try:
            self._send(device, packet)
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
        if self._on_power is not None and _turns_the_ac_on(code, packet):
            self._notify_power(device.id)

    def send_raw(self, device_id: str, frame_hex: str) -> None:
        device = self._require_device(device_id)
        packet = _packet(frame_hex)
        self._send(device, packet)
        # A raw frame carries no button name, so it can never be a power on:
        # the display arrows and the temperature steps must not re-arm Follow Me.

    def _notify_power(self, device_id: str) -> None:
        if self._on_power is None:
            return
        try:
            self._on_power(device_id)
        except Exception:
            logger.exception("Follow Me reactivation after power failed")

    def send_frame(self, device_id: str, frame: bytes) -> None:
        self._send(self._require_device(device_id), frame)

    def set_on_power(self, callback: Callable[[str], None]) -> None:
        self._on_power = callback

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


def _packet(frame_hex: str) -> bytes:
    try:
        return frame_from_hex(frame_hex)
    except IrFrameError as err:
        raise ValidationError("errors.code.frame", "IR frame is invalid") from err
