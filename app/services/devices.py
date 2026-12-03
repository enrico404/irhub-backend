import sqlite3
from datetime import datetime
from typing import cast
from uuid import uuid4

from app.adapters.storage import Database
from app.domain.clock import Clock, SystemClock
from app.domain.drivers import DeviceDriver, DiscoveredDevice
from app.domain.errors import (
    AppError,
    DeviceAlreadyExists,
    DeviceLocked,
    DeviceNotFound,
    DeviceUnsupported,
    ValidationError,
    WifiProvisioningDisabled,
)
from app.domain.records import AuthState, Device, DeviceModel, require_ipv4
from app.runtime import EventHub


class DeviceService:
    """Discovery, persistence, and reachability for managed RM mini devices."""

    def __init__(
        self,
        *,
        database: Database,
        driver: DeviceDriver,
        clock: Clock | None = None,
        events: EventHub | None = None,
        wifi_provisioning: bool = False,
    ) -> None:
        self._database = database
        self._driver = driver
        self._clock = clock if clock is not None else SystemClock()
        self._events = events
        self._wifi_provisioning = wifi_provisioning

    def list_devices(self) -> list[Device]:
        return self._database.list_devices()

    def discover(self, timeout: float) -> list[DiscoveredDevice]:
        return list(self._driver.discover(timeout))

    def add_device(self, *, ip: str, name: str) -> Device:
        require_ipv4(ip)
        found = self._driver.hello(ip)
        if found.model == "rm3_mini" or found.model == "rm4_mini":
            model = found.model
        else:
            raise DeviceUnsupported()
        if found.locked:
            raise DeviceLocked()
        for current in self._database.list_devices():
            if current.mac == found.mac:
                raise DeviceAlreadyExists()
        self._driver.connect(found.mac)
        self._driver.ping(found.mac)
        now = self._clock.now()
        device = Device(
            id=uuid4().hex,
            name=name,
            ip=found.ip,
            mac=found.mac,
            model=model,
            devtype=found.devtype,
            auth_state="authenticated",
            last_seen_at=now,
            created_at=now,
        )
        try:
            self._database.add_device(device)
        except sqlite3.IntegrityError as exc:
            raise DeviceAlreadyExists() from exc
        return device

    def update_device(self, device_id: str, *, name: str) -> Device:
        current = self._require(device_id)
        updated = Device(
            id=current.id,
            name=name,
            ip=current.ip,
            mac=current.mac,
            model=cast(DeviceModel, current.model),
            devtype=current.devtype,
            auth_state=cast(AuthState, current.auth_state),
            last_seen_at=current.last_seen_at,
            created_at=current.created_at,
        )
        self._database.update_device(updated)
        return updated

    def delete_device(self, device_id: str) -> None:
        self._require(device_id)
        self._database.delete_device(device_id)

    def test_connection(self, device_id: str) -> bool:
        device = self._require(device_id)
        try:
            self._driver.prepare(device.ip, device.mac, device.devtype)
            self._driver.ping(device.mac)
        except AppError:
            return False
        return True

    def refresh(self) -> list[dict[str, str]]:
        events: list[dict[str, str]] = []
        now = self._clock.now()
        for device in self._database.list_devices():
            try:
                self._driver.prepare(device.ip, device.mac, device.devtype)
                self._driver.ping(device.mac)
            except DeviceLocked:
                state: AuthState = "locked"
                seen = device.last_seen_at
                event = {"type": "device.locked", "device_id": device.id}
            except AppError:
                state = "failed"
                seen = device.last_seen_at
                event = {"type": "device.offline", "device_id": device.id}
            else:
                state = "authenticated"
                seen = now
                event = {"type": "device.online", "device_id": device.id}
            self._database.update_device_status(device.id, auth_state=state, last_seen_at=seen)
            if state == device.auth_state:
                continue
            if state in {"failed", "locked"}:
                event["level"] = "WARNING"
            events.append(event)
            self._emit(event)
        return events

    def provision_wifi(self, *, ssid: str, password: str, security: int) -> None:
        if not self._wifi_provisioning:
            raise WifiProvisioningDisabled()
        if not 1 <= len(ssid) <= 32 or any(ord(char) > 255 for char in ssid):
            raise ValidationError("errors.wifi.ssid", "Wi-Fi name must be 1 to 32 bytes")
        if len(password) > 35 or any(ord(char) > 255 for char in password):
            raise ValidationError("errors.wifi.password", "Wi-Fi password must be at most 35 bytes")
        if type(security) is not int or not 0 <= security <= 4:
            raise ValidationError("errors.wifi.security", "Wi-Fi security must be from 0 to 4")
        self._driver.provision_wifi(ssid, password, security)

    def _require(self, device_id: str) -> Device:
        device = self._database.get_device(device_id)
        if device is None:
            raise DeviceNotFound()
        return device

    def _emit(self, event: dict[str, str]) -> None:
        if self._events is not None:
            self._events.publish(event)


def _copy(
    device: Device,
    *,
    auth_state: AuthState,
    last_seen_at: datetime | None,
) -> Device:
    return Device(
        id=device.id,
        name=device.name,
        ip=device.ip,
        mac=device.mac,
        model=cast(DeviceModel, device.model),
        devtype=device.devtype,
        auth_state=auth_state,
        last_seen_at=last_seen_at,
        created_at=device.created_at,
    )
