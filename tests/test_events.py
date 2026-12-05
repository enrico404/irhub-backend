import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.records import Event
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.runtime import monitor_devices
from app.services.event_log import EventLog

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


class _FrozenClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _event(event_id: str, logged_at: datetime) -> Event:
    return Event(
        id=event_id,
        logged_at=logged_at,
        level="INFO",
        category="device",
        message="device.online",
        data={},
    )


def test_event_log_keeps_only_the_last_week() -> None:
    now = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
    database = Database(":memory:")
    database.add_event(_event("old", now - timedelta(days=7, seconds=1)))
    database.add_event(_event("week", now - timedelta(days=7)))
    database.add_event(_event("fresh", now))

    removed = EventLog(database=database, clock=_FrozenClock(now)).purge()

    assert removed == 1
    assert [event.id for event in database.list_events(limit=10)] == ["fresh", "week"]
    database.close()


class _Idle:
    def refresh(self) -> None:
        return None

    def purge(self) -> int:
        return 0

    def poll_saved(self) -> None:
        return None

    def tick(self) -> None:
        return None


@pytest.mark.asyncio
async def test_the_monitor_drops_events_older_than_a_week() -> None:
    now = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
    database = Database(":memory:")
    database.add_event(_event("old", now - timedelta(days=8)))
    database.add_event(_event("fresh", now))
    stop = asyncio.Event()
    idle = _Idle()
    task = asyncio.create_task(
        monitor_devices(
            idle,
            idle,
            idle,
            EventLog(database=database, clock=_FrozenClock(now)),
            0.01,
            stop,
        )
    )
    try:
        for _ in range(50):
            kept = [event.id for event in database.list_events(limit=10)]
            if kept == ["fresh"]:
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("old events were still in the log")
    finally:
        stop.set()
        await task
    database.close()
