from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

DiscoveredModel = Literal["rm3_mini", "rm4_mini", "unsupported", "unknown"]


@dataclass(frozen=True, slots=True)
class DiscoveredDevice:
    ip: str
    mac: str
    devtype: int
    model: DiscoveredModel
    name: str
    locked: bool


@runtime_checkable
class DeviceDriver(Protocol):
    """Operations every BroadLink transport must offer."""

    def discover(self, timeout: float = 5) -> Sequence[DiscoveredDevice]: ...

    def hello(self, ip: str) -> DiscoveredDevice: ...

    def prepare(self, ip: str, mac: str, devtype: int) -> None: ...

    def connect(self, mac: str) -> None: ...

    def learn(self, mac: str, timeout: float) -> bytes: ...

    def cancel_learn(self, mac: str) -> None: ...

    def send(self, mac: str, frame: bytes) -> None: ...

    def provision_wifi(self, ssid: str, password: str, security: int) -> None: ...

    def ping(self, mac: str) -> None: ...
