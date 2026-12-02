from collections.abc import Sequence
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
    ValidationError,
)
from app.domain.records import Code, Device, Remote
from app.ir.frames import IrFrameError, decode_pulses, frame_from_hex, frame_to_hex
from app.runtime import EventHub
from app.services.gate import DeviceGate

MAX_IMPORT_CODES = 200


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

    def update_remote(self, remote_id: str, *, name: str) -> Remote:
        current = self._require_remote(remote_id)
        updated = Remote(
            id=current.id,
            device_id=current.device_id,
            name=name,
            icon=current.icon,
            sort_order=current.sort_order,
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
                self._emit({"type": "learn.timeout", "remote_id": remote.id})
                raise
            except LearnCancelled:
                self._emit({"type": "learn.cancelled", "remote_id": remote.id})
                raise
            code = self._store_code(remote.id, name=name, frame=frame, label=None)
            self._emit({"type": "learn.captured", "remote_id": remote.id, "code_id": code.id})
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
        device = self._require_device(remote.device_id)
        self._send(device, frame_from_hex(code.frame_hex))

    def send_raw(self, device_id: str, frame_hex: str) -> None:
        device = self._require_device(device_id)
        self._send(device, _packet(frame_hex))

    def send_frame(self, device_id: str, frame: bytes) -> None:
        self._send(self._require_device(device_id), frame)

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
