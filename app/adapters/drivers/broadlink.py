import logging
import threading
import time
from collections.abc import Sequence
from typing import Any

import broadlink
from broadlink import exceptions

from app.adapters.drivers.catalog import classify_devtype
from app.domain.drivers import DiscoveredDevice
from app.domain.errors import DeviceLocked, DeviceUnreachable, LearnCancelled, LearnTimeout

logger = logging.getLogger("irhub.driver")
REARM_SECONDS = 25


class BroadlinkDriver:
    """Transport that talks to real RM mini devices through python-broadlink."""

    def __init__(self) -> None:
        self._devices: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._learning: set[str] = set()
        self._cancel: set[str] = set()

    def discover(self, timeout: float = 5) -> Sequence[DiscoveredDevice]:
        found = broadlink.discover(timeout=max(1, int(timeout)))
        return [self._remember(device) for device in found]

    def hello(self, ip: str) -> DiscoveredDevice:
        try:
            device = broadlink.hello(ip, timeout=3)
        except (OSError, exceptions.BroadlinkException) as exc:
            raise DeviceUnreachable() from exc
        return self._remember(device)

    def prepare(self, ip: str, mac: str, devtype: int) -> None:
        formatted = _format_mac(mac)
        if formatted in self._devices:
            return
        self._devices[formatted] = broadlink.gendevice(
            devtype, (ip, 80), formatted.replace(":", "")
        )

    def connect(self, mac: str) -> None:
        device = self._require(mac)
        if bool(device.is_locked):
            raise DeviceLocked()
        try:
            authenticated = bool(device.auth())
        except (OSError, exceptions.BroadlinkException) as exc:
            raise DeviceUnreachable() from exc
        if not authenticated:
            raise DeviceUnreachable()

    def learn(self, mac: str, timeout: float) -> bytes:
        device = self._require(mac)
        with self._lock:
            self._learning.add(mac)
        try:
            self._arm(device)
            armed_at = time.monotonic()
            deadline = armed_at + timeout
            while time.monotonic() < deadline:
                with self._lock:
                    cancelled = mac in self._cancel
                if cancelled:
                    raise LearnCancelled()
                try:
                    payload = device.check_data()
                except exceptions.StorageError:
                    payload = None
                except (OSError, exceptions.BroadlinkException):
                    payload = None
                    if self._rearm(device, reauth=True):
                        armed_at = time.monotonic()
                if payload:
                    return bytes(payload)
                if time.monotonic() - armed_at > REARM_SECONDS and self._rearm(device):
                    armed_at = time.monotonic()
                time.sleep(0.2)
            raise LearnTimeout()
        finally:
            with self._lock:
                self._learning.discard(mac)
                self._cancel.discard(mac)

    def _arm(self, device: Any) -> None:
        try:
            device.enter_learning()
        except (OSError, exceptions.BroadlinkException) as exc:
            raise DeviceUnreachable() from exc

    def _rearm(self, device: Any, *, reauth: bool = False) -> bool:
        try:
            if reauth:
                device.auth()
            device.enter_learning()
        except (OSError, exceptions.BroadlinkException):
            return False
        return True

    def cancel_learn(self, mac: str) -> None:
        with self._lock:
            if mac in self._learning:
                self._cancel.add(mac)

    def send(self, mac: str, frame: bytes) -> None:
        device = self._require(mac)
        try:
            device.send_data(frame)
        except (OSError, exceptions.BroadlinkException) as exc:
            raise DeviceUnreachable() from exc

    def provision_wifi(self, ssid: str, password: str, security: int) -> None:
        logger.info("Provisioning a BroadLink device onto Wi-Fi network %s", ssid)
        try:
            broadlink.setup(ssid, password, security)
        except Exception as exc:
            logger.warning("Wi-Fi provisioning failed: %s", type(exc).__name__)
            raise DeviceUnreachable() from None

    def ping(self, mac: str) -> None:
        with self._lock:
            if mac in self._learning:
                return
        device = self._require(mac)
        if bool(device.is_locked):
            raise DeviceLocked()
        host = device.host
        address = host[0] if isinstance(host, tuple) else str(host)
        port = host[1] if isinstance(host, tuple) and len(host) > 1 else 80
        try:
            broadlink.ping(address, port)
            device.auth()
        except (OSError, exceptions.BroadlinkException) as exc:
            raise DeviceUnreachable() from exc

    def _require(self, mac: str) -> Any:
        device = self._devices.get(mac)
        if device is None:
            raise DeviceUnreachable()
        return device

    def _remember(self, device: Any) -> DiscoveredDevice:
        mac = _format_mac(device.mac)
        self._devices[mac] = device
        host = device.host
        ip = host[0] if isinstance(host, tuple) else str(host)
        name = str(device.name or device.model or "BroadLink")
        return DiscoveredDevice(
            ip=ip,
            mac=mac,
            devtype=int(device.devtype),
            model=classify_devtype(int(device.devtype)),
            name=name,
            locked=bool(device.is_locked),
        )


def _format_mac(value: object) -> str:
    if isinstance(value, bytes):
        return value.hex(":")
    if isinstance(value, str):
        digits = "".join(character for character in value if character in "0123456789abcdefABCDEF")
        if len(digits) == 12:
            lowered = digits.lower()
            return ":".join(lowered[index : index + 2] for index in range(0, 12, 2))
        return value.lower()
    raise DeviceUnreachable()
