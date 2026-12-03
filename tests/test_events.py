from datetime import UTC, datetime

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.records import Event
from app.domain.settings import settings_from_mapping
from app.main import create_app

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_recent_events_are_listed_newest_first() -> None:
    database = Database(":memory:")
    database.add_event(
        Event(
            id="older",
            logged_at=datetime(2026, 12, 2, 11, 0, tzinfo=UTC),
            level="INFO",
            category="device",
            message="Online",
            data={},
        )
    )
    database.add_event(
        Event(
            id="newer",
            logged_at=NOW,
            level="ERROR",
            category="follow",
            message="Offline",
            data={"device_id": "room"},
        )
    )
    app = create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        denied = await client.get("/api/events", headers={"Authorization": "Bearer no"})
        assert denied.status_code == 401
        listed = await client.get("/api/events")
        assert [item["id"] for item in listed.json()] == ["newer", "older"]
        follow = await client.get("/api/events", params={"category": "follow"})
        assert [item["message"] for item in follow.json()] == ["Offline"]
        sensor = await client.post(
            "/api/sensors",
            json={"name": "Stanza", "adapter_type": "manual", "config": {}},
        )
        assert sensor.status_code == 201
        reading = await client.post(
            f"/api/sensors/{sensor.json()['id']}/readings",
            json={"temperature_c": 21.5},
        )
        assert reading.status_code == 201
        logged = await client.get("/api/events", params={"category": "sensor"})
        assert logged.json()[0]["message"] == "sensor.reading"
        assert logged.json()[0]["data"]["temperature_c"] == 21.5
    database.close()
