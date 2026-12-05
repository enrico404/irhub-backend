import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import uvicorn
from fastapi import FastAPI

from app.adapters.sensors.http import UrllibJsonClient
from app.adapters.sensors.tapo import LibraryTapoReader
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
from app.domain.records import Event, EventLevel
from app.domain.settings import Settings
from app.runtime import EventHub, monitor_devices, monitor_routines
from app.services.devices import DeviceService
from app.services.drivers import create_driver
from app.services.event_log import EventLog
from app.services.follow_me import FollowMeEngine
from app.services.gate import DeviceGate
from app.services.remotes import RemoteService
from app.services.scheduler import Scheduler
from app.services.sensors import SensorService
from app.web import announce, attach_frontend

logger = logging.getLogger("irhub")

# Routines are checked on their own clock. A thirty-second tick means a routine that
# becomes due at :00 is at most half a minute late, well inside the late window.
ROUTINE_INTERVAL_SECONDS = 30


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

    reactivate_lock = threading.Lock()
    reactivate_timers: dict[str, threading.Timer] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        events.bind(asyncio.get_running_loop())
        stop = asyncio.Event()
        device_task = asyncio.create_task(
            monitor_devices(
                app.state.devices,
                app.state.sensors,
                app.state.follow_me,
                app.state.event_log,
                resolved.status_interval_seconds,
                stop,
            )
        )
        # A tighter clock than the device ping, so an on-time routine stays on time.
        routine_task = asyncio.create_task(
            monitor_routines(
                app.state.scheduler,
                min(ROUTINE_INTERVAL_SECONDS, resolved.status_interval_seconds),
                stop,
            )
        )
        try:
            yield
        finally:
            stop.set()
            with reactivate_lock:
                for timer in reactivate_timers.values():
                    timer.cancel()
                reactivate_timers.clear()
            await device_task
            await routine_task

    app = FastAPI(title="IRHub", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.driver = selected
    app.state.database = store
    app.state.events = events
    app.state.event_log = EventLog(database=store)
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
        events=events,
    )

    def enable_profile(profile_id: str) -> None:
        engine.set_enabled(profile_id, True)

    def disable_profile(profile_id: str) -> None:
        engine.set_enabled(profile_id, False)

    def activate_profile(profile_id: str) -> None:
        engine.activate(profile_id)

    def on_power(remote_id: str) -> None:
        remote = store.get_remote(remote_id)
        if remote is None:
            return
        device_id = remote.device_id
        enabled = any(
            profile.device_id == device_id and profile.enabled for profile in engine.list_profiles()
        )
        if not enabled:
            return

        def run() -> None:
            with reactivate_lock:
                reactivate_timers.pop(device_id, None)
            try:
                engine.power_on(device_id, remote_id=remote_id)
            except Exception:
                logging.getLogger("irhub.follow_me").exception("Follow Me reactivation failed")

        with reactivate_lock:
            existing = reactivate_timers.pop(device_id, None)
            if existing is not None:
                existing.cancel()
            timer = threading.Timer(1.5, run)
            timer.daemon = True
            reactivate_timers[device_id] = timer
            timer.start()

    def on_power_off(remote_id: str) -> None:
        remote = store.get_remote(remote_id)
        if remote is None:
            return
        try:
            engine.power_off(remote.device_id, remote_id=remote_id)
        except Exception:
            logging.getLogger("irhub.follow_me").exception("Follow Me pause after power off failed")

    app.state.remotes.set_on_power(on_power)
    app.state.remotes.set_on_power_off(on_power_off)
    app.state.follow_me = engine
    app.state.scheduler = Scheduler(
        database=store,
        send=app.state.remotes.send_code,
        enable=enable_profile,
        disable=disable_profile,
        wait=time.sleep,
        clock=SystemClock(),
        send_named=app.state.remotes.send_code_by_name,
        send_temperature=app.state.remotes.send_midea_temperature,
        step_temperature=app.state.remotes.step_midea_temperature,
        activate=activate_profile,
        events=events,
    )
    app.state.sensors = SensorService(
        database=store,
        http=UrllibJsonClient(),
        events=events,
        retention_days=resolved.sensor_retention_days,
        tapo=LibraryTapoReader(),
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
    app.state.frontend_ready = attach_frontend(app)
    return app


def _store_event(database: Database, event: Mapping[str, Any]) -> None:
    kind = event.get("type")
    label = kind.strip() if isinstance(kind, str) and kind.strip() else "event"
    raw_level = event.get("level")
    level = raw_level if raw_level in {"DEBUG", "INFO", "WARNING", "ERROR"} else "INFO"
    database.add_event(
        Event(
            id=uuid4().hex,
            logged_at=datetime.now(UTC),
            level=cast("EventLevel", level),
            category=label.split(".", 1)[0],
            message=label,
            data={key: value for key, value in event.items() if key not in {"type", "level"}},
        )
    )


def serve(settings: Settings | None = None) -> None:
    resolved = settings if settings is not None else load_settings()
    app = create_app(resolved)
    announce(resolved, frontend_ready=bool(app.state.frontend_ready))
    uvicorn.run(
        app,
        host=resolved.host,
        port=resolved.port,
        log_level=resolved.log_level.lower(),
    )
