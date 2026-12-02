import threading

from app.domain.errors import DeviceBusy


class DeviceGate:
    """One infrared operation per device. A second caller is rejected."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._held: set[str] = set()

    def acquire(self, mac: str) -> None:
        with self._guard:
            if mac in self._held:
                raise DeviceBusy()
            self._held.add(mac)

    def release(self, mac: str) -> None:
        with self._guard:
            self._held.discard(mac)
