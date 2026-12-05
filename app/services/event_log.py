from datetime import timedelta

from app.adapters.storage import Database
from app.domain.clock import Clock, SystemClock

# A week of device, send, and sensor events is enough to see what happened.
# Older rows stay in SQLite forever otherwise, and the file only grows.
RETENTION = timedelta(days=7)


class EventLog:
    """Stored events, trimmed to the last week."""

    def __init__(self, database: Database, clock: Clock | None = None) -> None:
        self._database = database
        self._clock = clock if clock is not None else SystemClock()

    def purge(self) -> int:
        return self._database.delete_events_before(self._clock.now() - RETENTION)
