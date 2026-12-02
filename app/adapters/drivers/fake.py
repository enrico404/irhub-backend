import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass

from app.adapters.drivers.catalog import classify_devtype
from app.domain.drivers import DiscoveredDevice
from app.domain.errors import DeviceLocked, DeviceUnreachable, LearnCancelled, LearnTimeout

logger = logging.getLogger("irhub.driver")


@dataclass(frozen=True, slots=True)
class FakeDevice:
    ip: str
    mac: str
    devtype: int
    name: str = "BroadLink"
    locked: bool = False


class FakeDriver:
    """In-memory BroadLink transport.

    The Wi-Fi password is accepted only for the duration of the call and is
    never stored or written to the log.
    """

    def __init__(self, devices: Sequence[FakeDevice] | None = None) -> None:
        self._devices = list(devices or [])
        self.reachable = {device.mac for device in self._devices}
        self.provision_calls: list[tuple[str, int]] = []
        self.sent: list[tuple[str, bytes]] = []
        self.learn_queue: dict[str, list[bytes]] = {}
        self.hold_learn = threading.Event()
        self.hold_learn.set()
        self.learn_started = threading.Event()
        self._authenticated: set[str] = set()
        self._lock = threading.Lock()
        self._learning: set[str] = set()
        self._cancel: set[str] = set()

    def discover(self, timeout: float = 5) -> list[DiscoveredDevice]:
        del timeout
        return [self._view(device) for device in self._devices if device.mac in self.reachable]

    def hello(self, ip: str) -> DiscoveredDevice:
        device = self._by_ip(ip)
        if device.mac not in self.reachable:
            raise DeviceUnreachable()
        return self._view(device)

    def prepare(self, ip: str, mac: str, devtype: int) -> None:
        del ip, devtype
        self._by_mac(mac)

    def connect(self, mac: str) -> None:
        device = self._by_mac(mac)
        if device.locked:
            raise DeviceLocked()
        if mac not in self.reachable:
            raise DeviceUnreachable()
        self._authenticated.add(mac)

    def learn(self, mac: str, timeout: float) -> bytes:
        self._require_ready(mac)
        self.learn_started.clear()
        with self._lock:
            self._learning.add(mac)
        self.learn_started.set()
        try:
            deadline = time.monotonic() + timeout
            while True:
                with self._lock:
                    cancelled = mac in self._cancel
                if cancelled:
                    raise LearnCancelled()
                if self.hold_learn.is_set():
                    queue = self.learn_queue.get(mac, [])
                    if queue:
                        return queue.pop(0)
                    raise LearnTimeout()
                if time.monotonic() >= deadline:
                    raise LearnTimeout()
                time.sleep(0.01)
        finally:
            with self._lock:
                self._learning.discard(mac)
                self._cancel.discard(mac)

    def cancel_learn(self, mac: str) -> None:
        with self._lock:
            if mac in self._learning:
                self._cancel.add(mac)

    def send(self, mac: str, frame: bytes) -> None:
        self._require_ready(mac)
        self.sent.append((mac, bytes(frame)))

    def provision_wifi(self, ssid: str, password: str, security: int) -> None:
        del password
        logger.info("Provisioning Wi-Fi network %s", ssid)
        self.provision_calls.append((ssid, security))

    def ping(self, mac: str) -> None:
        device = self._by_mac(mac)
        if device.locked:
            raise DeviceLocked()
        if mac not in self.reachable:
            raise DeviceUnreachable()

    def _require_ready(self, mac: str) -> FakeDevice:
        device = self._by_mac(mac)
        if device.locked:
            raise DeviceLocked()
        if mac not in self.reachable or mac not in self._authenticated:
            raise DeviceUnreachable()
        return device

    def _by_ip(self, ip: str) -> FakeDevice:
        for device in self._devices:
            if device.ip == ip:
                return device
        raise DeviceUnreachable()

    def _by_mac(self, mac: str) -> FakeDevice:
        for device in self._devices:
            if device.mac == mac:
                return device
        raise DeviceUnreachable()

    def _view(self, device: FakeDevice) -> DiscoveredDevice:
        model = classify_devtype(device.devtype)
        return DiscoveredDevice(
            ip=device.ip,
            mac=device.mac,
            devtype=device.devtype,
            model=model,
            name=device.name,
            locked=device.locked,
        )
