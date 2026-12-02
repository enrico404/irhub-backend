import logging
from collections.abc import Sequence
from dataclasses import dataclass

from app.adapters.drivers.catalog import classify_devtype
from app.domain.drivers import DiscoveredDevice
from app.domain.errors import DeviceLocked, DeviceUnreachable, LearnTimeout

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
        self._authenticated: set[str] = set()

    def discover(self, timeout: float = 5) -> list[DiscoveredDevice]:
        del timeout
        return [self._view(device) for device in self._devices if device.mac in self.reachable]

    def hello(self, ip: str) -> DiscoveredDevice:
        device = self._by_ip(ip)
        if device.mac not in self.reachable:
            raise DeviceUnreachable()
        return self._view(device)

    def connect(self, mac: str) -> None:
        device = self._by_mac(mac)
        if device.locked:
            raise DeviceLocked()
        if mac not in self.reachable:
            raise DeviceUnreachable()
        self._authenticated.add(mac)

    def learn(self, mac: str, timeout: float) -> bytes:
        del timeout
        self._require_ready(mac)
        queue = self.learn_queue.get(mac, [])
        if not queue:
            raise LearnTimeout()
        return queue.pop(0)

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
