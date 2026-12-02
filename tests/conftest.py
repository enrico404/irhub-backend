from collections.abc import AsyncIterator

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.settings import settings_from_mapping
from app.main import create_app

_SETTINGS_KEYS = (
    "HOST",
    "PORT",
    "ALLOW_PUBLIC_BIND",
    "DATABASE_PATH",
    "ACCESS_TOKEN",
    "BROADLINK_DRIVER",
    "LOG_LEVEL",
    "WIFI_PROVISIONING",
    "STATUS_INTERVAL_SECONDS",
    "SENSOR_RETENTION_DAYS",
)


@pytest.fixture(autouse=True)
def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _SETTINGS_KEYS:
        monkeypatch.delenv(key, raising=False)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--hardware",
        action="store_true",
        default=False,
        help="Run tests that talk to a real BroadLink device",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--hardware"):
        return
    skip = pytest.mark.skip(reason="pass --hardware to run tests against a real BroadLink device")
    for item in items:
        if "hardware" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    database = Database(":memory:")
    app = create_app(settings_from_mapping({}), database=database)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http
    database.close()
