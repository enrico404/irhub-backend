from app.adapters.drivers.broadlink import BroadlinkDriver
from app.adapters.drivers.fake import FakeDriver
from app.domain.drivers import DeviceDriver
from app.domain.settings import DriverName


def create_driver(name: DriverName) -> DeviceDriver:
    if name == "fake":
        return FakeDriver()
    return BroadlinkDriver()
