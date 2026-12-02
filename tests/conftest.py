from collections.abc import AsyncIterator

import httpx
import pytest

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
)


@pytest.fixture(autouse=True)
def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _SETTINGS_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(settings_from_mapping({})))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http
