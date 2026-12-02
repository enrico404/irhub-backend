from collections.abc import Sequence


class FakeDriver:
    """In-memory BroadLink transport with no devices.

    Learning, sending, and Wi-Fi provisioning are intentionally unavailable
    until a later phase. The password passed to provisioning is never stored.
    """

    def discover(self) -> Sequence[object]:
        return []

    def hello(self, ip: str) -> object:
        raise NotImplementedError

    def connect(self, device: object) -> None:
        raise NotImplementedError

    def learn(self, timeout: float) -> bytes:
        raise NotImplementedError

    def send(self, frame: bytes) -> None:
        raise NotImplementedError

    def provision_wifi(self, ssid: str, password: str, security: int) -> None:
        raise NotImplementedError

    def ping(self) -> None:
        raise NotImplementedError
