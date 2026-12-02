import pytest

from app.adapters.drivers.broadlink import BroadlinkDriver


@pytest.mark.hardware
def test_real_driver_can_discover_devices() -> None:
    found = BroadlinkDriver().discover(timeout=2)

    assert isinstance(found, list)
