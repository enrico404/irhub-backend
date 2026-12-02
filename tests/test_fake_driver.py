import pytest

from app.adapters.drivers.fake import FakeDriver
from app.domain.drivers import DeviceDriver
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.services.drivers import create_driver


def test_fake_driver_discovers_nothing() -> None:
    assert FakeDriver().discover() == []


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("hello", ("192.0.2.10",)),
        ("connect", (object(),)),
        ("learn", (30.0,)),
        ("send", (b"\x26",)),
        ("provision_wifi", ("ssid", "secret", 3)),
        ("ping", ()),
    ],
)
def test_unset_fake_driver_operations_raise(method: str, args: tuple[object, ...]) -> None:
    driver = FakeDriver()

    with pytest.raises(NotImplementedError):
        getattr(driver, method)(*args)


def test_fake_driver_matches_the_device_driver_contract() -> None:
    assert isinstance(FakeDriver(), DeviceDriver)


def test_create_driver_returns_the_in_memory_driver() -> None:
    driver = create_driver("fake")

    assert isinstance(driver, FakeDriver)
    assert driver.discover() == []


def test_real_driver_is_not_available_yet() -> None:
    with pytest.raises(NotImplementedError):
        create_driver("real")


def test_app_starts_with_the_fake_driver() -> None:
    app = create_app(settings_from_mapping({}))

    assert isinstance(app.state.driver, FakeDriver)


def test_app_does_not_start_when_the_real_driver_is_selected() -> None:
    settings = settings_from_mapping({"BROADLINK_DRIVER": "real", "ACCESS_TOKEN": "local-secret"})

    with pytest.raises(NotImplementedError):
        create_app(settings)
