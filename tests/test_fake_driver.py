from app.adapters.drivers.broadlink import BroadlinkDriver
from app.adapters.drivers.fake import FakeDriver
from app.adapters.storage import Database
from app.domain.drivers import DeviceDriver
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.services.drivers import create_driver


def test_fake_driver_discovers_nothing_until_devices_are_configured() -> None:
    assert FakeDriver().discover() == []


def test_fake_driver_matches_the_device_driver_contract() -> None:
    assert isinstance(FakeDriver(), DeviceDriver)


def test_create_driver_returns_the_in_memory_driver() -> None:
    driver = create_driver("fake")

    assert isinstance(driver, FakeDriver)
    assert driver.discover() == []


def test_real_driver_uses_the_broadlink_library() -> None:
    assert isinstance(create_driver("real"), BroadlinkDriver)


def test_app_starts_with_the_fake_driver() -> None:
    database = Database(":memory:")
    app = create_app(settings_from_mapping({}), database=database)

    assert isinstance(app.state.driver, FakeDriver)
    database.close()


def test_app_starts_with_the_real_driver_when_selected() -> None:
    database = Database(":memory:")
    settings = settings_from_mapping({"BROADLINK_DRIVER": "real", "ACCESS_TOKEN": "local-secret"})

    app = create_app(settings, database=database)

    assert isinstance(app.state.driver, BroadlinkDriver)
    database.close()
