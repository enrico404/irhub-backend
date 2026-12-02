import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI

from app.adapters.sensors.http import UrllibJsonClient
from app.adapters.storage import Database
from app.api.devices import router as devices_router
from app.api.errors import register_exception_handlers
from app.api.events import router as events_router
from app.api.follow_me import router as follow_me_router
from app.api.health import router as health_router
from app.api.remotes import router as remotes_router
from app.api.routines import router as routines_router
from app.api.sensors import router as sensors_router
from app.api.ws import router as ws_router
from app.config import load_settings
from app.domain.clock import SystemClock
from app.domain.drivers import DeviceDriver
from app.domain.records import Event
from app.domain.settings import Settings
from app.runtime import EventHub, monitor_devices
from app.services.devices import DeviceService
from app.services.drivers import create_driver
from app.services.follow_me import FollowMeEngine
from app.services.gate import DeviceGate
from app.services.remotes import RemoteService
from app.services.scheduler import Scheduler
from app.services.sensors import SensorService

logger = logging.getLogger("irhub")


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    driver: DeviceDriver | None = None,
) -> FastAPI:
    resolved = settings if settings is not None else load_settings()
    if resolved.access_token is None:
        logger.warning(
            "ACCESS_TOKEN is not set. The API is open to anyone who can reach it. "
            "Set ACCESS_TOKEN before using the app on a shared network."
        )
    selected = driver if driver is not None else create_driver(resolved.broadlink_driver)
    store = database if database is not None else Database(resolved.database_path)
    events = EventHub()
    events.listen(lambda event: _store_event(store, event))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        events.bind(asyncio.get_running_loop())
        stop = asyncio.Event()
        task = asyncio.create_task(
            monitor_devices(
                app.state.devices,
                app.state.sensors,
                app.state.scheduler,
                app.state.follow_me,
                resolved.status_interval_seconds,
                stop,
            )
        )
        try:
            yield
        finally:
            stop.set()
            await task

    app = FastAPI(title="IRHub", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.driver = selected
    app.state.database = store
    app.state.events = events
    gate = DeviceGate()
    app.state.devices = DeviceService(
        database=store,
        driver=selected,
        events=events,
        wifi_provisioning=resolved.wifi_provisioning,
    )
    app.state.remotes = RemoteService(
        database=store,
        driver=selected,
        gate=gate,
        events=events,
    )
    engine = FollowMeEngine(
        database=store,
        send=app.state.remotes.send_frame,
        clock=SystemClock(),
    )

    def enable_profile(profile_id: str) -> None:
        engine.set_enabled(profile_id, True)

    def disable_profile(profile_id: str) -> None:
        engine.set_enabled(profile_id, False)

    app.state.follow_me = engine
    app.state.scheduler = Scheduler(
        database=store,
        send=app.state.remotes.send_code,
        enable=enable_profile,
        disable=disable_profile,
        wait=time.sleep,
        clock=SystemClock(),
    )
    app.state.sensors = SensorService(
        database=store,
        http=UrllibJsonClient(),
        events=events,
        retention_days=resolved.sensor_retention_days,
    )
    register_exception_handlers(app)
    app.include_router(health_router, prefix="/api")
    app.include_router(devices_router, prefix="/api")
    app.include_router(events_router, prefix="/api")
    app.include_router(remotes_router, prefix="/api")
    app.include_router(sensors_router, prefix="/api")
    app.include_router(routines_router, prefix="/api")
    app.include_router(follow_me_router, prefix="/api")
    app.include_router(ws_router, prefix="/api")
    return app


def _store_event(database: Database, event: Mapping[str, Any]) -> None:
    kind = event.get("type")
    label = kind.strip() if isinstance(kind, str) and kind.strip() else "event"
    database.add_event(
        Event(
            id=uuid4().hex,
            logged_at=datetime.now(UTC),
            level="INFO",
            category=label.split(".", 1)[0],
            message=label,
            data={key: value for key, value in event.items() if key != "type"},
        )
    )


def serve(settings: Settings | None = None) -> None:
    resolved = settings if settings is not None else load_settings()
    uvicorn.run(
        create_app(resolved),
        host=resolved.host,
        port=resolved.port,
        log_level=resolved.log_level.lower(),
    )
