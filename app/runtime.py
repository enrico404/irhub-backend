import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger("irhub")


class EventHub:
    """Fan-out for device, routine, and Follow Me events."""

    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue[dict[str, Any]]] = []
        self._listeners: list[Callable[[Mapping[str, Any]], None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    def listen(self, listener: Callable[[Mapping[str, Any]], None]) -> None:
        self._listeners.append(listener)

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    def publish(self, event: Mapping[str, Any]) -> None:
        payload = dict(event)
        for listener in list(self._listeners):
            try:
                listener(payload)
            except Exception:
                logger.exception("Event listener failed")
        loop = self._loop
        if loop is None or loop.is_closed():
            self._deliver(payload)
            return
        loop.call_soon_threadsafe(self._deliver, payload)

    def _deliver(self, payload: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            queue.put_nowait(payload)


async def monitor_devices(
    devices: Any,
    sensors: Any,
    scheduler: Any,
    follow_me: Any,
    interval: float,
    stop: asyncio.Event,
) -> None:
    """Ping devices, drop old readings, run routines, and advance Follow Me."""
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            await asyncio.to_thread(devices.refresh)
        except Exception:
            logger.exception("Device status refresh failed")
        try:
            await asyncio.to_thread(sensors.purge)
        except Exception:
            logger.exception("Sensor retention purge failed")
        try:
            await asyncio.to_thread(scheduler.tick)
        except Exception:
            logger.exception("Routine tick failed")
        try:
            await asyncio.to_thread(follow_me.tick)
        except Exception:
            logger.exception("Follow Me tick failed")
