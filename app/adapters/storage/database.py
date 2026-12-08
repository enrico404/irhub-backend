import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import cast

from app.domain.records import (
    Code,
    Codec,
    Device,
    Event,
    FollowMeProfile,
    Reading,
    Remote,
    Routine,
    RoutineRun,
    RoutineStep,
    RoutineTrigger,
    Sensor,
)

_MIGRATIONS = Path(__file__).resolve().parent / "migrations"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _dump(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _load(value: str) -> object:
    return json.loads(value)


class Database:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._txn = threading.local()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self.migrate()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def migrate(self) -> None:
        with self._lock:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)"
            )
            self._connection.commit()
            applied = {
                int(row["version"])
                for row in self._connection.execute("SELECT version FROM schema_migrations")
            }
            for path in sorted(_MIGRATIONS.glob("*.sql")):
                version = int(path.name.split("_", 1)[0])
                if version in applied:
                    continue
                self._connection.executescript(path.read_text(encoding="utf-8"))
                self._connection.execute(
                    "INSERT INTO schema_migrations (version) VALUES (?)",
                    (version,),
                )
                self._connection.commit()
            self._connection.execute("PRAGMA foreign_keys = ON")

    def add_device(self, device: Device) -> None:
        self._execute(
            """
            INSERT INTO devices (
                id, name, ip, mac, model, devtype, auth_state, last_seen_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                device.id,
                device.name,
                device.ip,
                device.mac,
                device.model,
                device.devtype,
                device.auth_state,
                _iso(device.last_seen_at),
                _iso(device.created_at),
            ),
        )

    def update_device_status(
        self,
        device_id: str,
        *,
        auth_state: str,
        last_seen_at: datetime | None,
    ) -> None:
        self._execute(
            "UPDATE devices SET auth_state = ?, last_seen_at = ? WHERE id = ?",
            (auth_state, _iso(last_seen_at), device_id),
        )

    def update_device(self, device: Device) -> None:
        self._execute(
            """
            UPDATE devices
            SET name = ?, ip = ?, mac = ?, model = ?, devtype = ?, auth_state = ?,
                last_seen_at = ?, created_at = ?
            WHERE id = ?
            """,
            (
                device.name,
                device.ip,
                device.mac,
                device.model,
                device.devtype,
                device.auth_state,
                _iso(device.last_seen_at),
                _iso(device.created_at),
                device.id,
            ),
        )

    def get_device(self, device_id: str) -> Device | None:
        row = self._one("SELECT * FROM devices WHERE id = ?", (device_id,))
        return None if row is None else _device(row)

    def list_devices(self) -> list[Device]:
        rows = self._all("SELECT * FROM devices ORDER BY name, id")
        return [_device(row) for row in rows]

    def delete_device(self, device_id: str) -> None:
        self._execute("DELETE FROM devices WHERE id = ?", (device_id,))

    def add_remote(self, remote: Remote) -> None:
        self._execute(
            """
            INSERT INTO remotes (
                id, device_id, name, icon, sort_order, sensor_id, target_c, fan_level, power, brand
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                remote.id,
                remote.device_id,
                remote.name,
                remote.icon,
                remote.sort_order,
                remote.sensor_id,
                remote.target_c,
                remote.fan_level,
                remote.power,
                remote.brand,
            ),
        )

    def get_remote(self, remote_id: str) -> Remote | None:
        row = self._one("SELECT * FROM remotes WHERE id = ?", (remote_id,))
        return None if row is None else _remote(row)

    def list_remotes(self, device_id: str) -> list[Remote]:
        rows = self._all(
            "SELECT * FROM remotes WHERE device_id = ? ORDER BY sort_order, id",
            (device_id,),
        )
        return [_remote(row) for row in rows]

    def update_remote(self, remote: Remote) -> None:
        self._execute(
            """
            UPDATE remotes
            SET name = ?, icon = ?, sort_order = ?, sensor_id = ?, target_c = ?,
                fan_level = ?, power = ?, brand = ?
            WHERE id = ?
            """,
            (
                remote.name,
                remote.icon,
                remote.sort_order,
                remote.sensor_id,
                remote.target_c,
                remote.fan_level,
                remote.power,
                remote.brand,
                remote.id,
            ),
        )

    def delete_remote(self, remote_id: str) -> None:
        self._execute("DELETE FROM remotes WHERE id = ?", (remote_id,))

    def add_code(self, code: Code) -> None:
        self._execute(
            """
            INSERT INTO codes (
                id, remote_id, name, frame_hex, pulses_us, label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code.id,
                code.remote_id,
                code.name,
                code.frame_hex,
                _dump(list(code.pulses_us)),
                code.label,
                _iso(code.created_at),
            ),
        )

    def get_code(self, code_id: str) -> Code | None:
        row = self._one("SELECT * FROM codes WHERE id = ?", (code_id,))
        return None if row is None else _code(row)

    def list_codes(self, remote_id: str) -> list[Code]:
        rows = self._all(
            "SELECT * FROM codes WHERE remote_id = ? ORDER BY created_at, id",
            (remote_id,),
        )
        return [_code(row) for row in rows]

    def delete_code(self, code_id: str) -> None:
        self._execute("DELETE FROM codes WHERE id = ?", (code_id,))

    def add_routine(self, routine: Routine) -> None:
        self._execute(
            """
            INSERT INTO routines (
                id, name, enabled, timezone, missed_policy, recover_within_minutes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                routine.id,
                routine.name,
                int(routine.enabled),
                routine.timezone,
                routine.missed_policy,
                routine.recover_within_minutes,
                _iso(routine.created_at),
            ),
        )

    def delete_routine(self, routine_id: str) -> None:
        self._execute("DELETE FROM routines WHERE id = ?", (routine_id,))

    def update_routine(self, routine: Routine) -> None:
        self._execute(
            """
            UPDATE routines
            SET name = ?, enabled = ?, timezone = ?, missed_policy = ?,
                recover_within_minutes = ?
            WHERE id = ?
            """,
            (
                routine.name,
                int(routine.enabled),
                routine.timezone,
                routine.missed_policy,
                routine.recover_within_minutes,
                routine.id,
            ),
        )

    def list_routines(self) -> list[Routine]:
        return [_routine(row) for row in self._all("SELECT * FROM routines ORDER BY name, id")]

    def add_trigger(self, trigger: RoutineTrigger) -> None:
        self._execute(
            """
            INSERT INTO routine_triggers (id, routine_id, type, weekdays, hour, minute)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                trigger.id,
                trigger.routine_id,
                trigger.type,
                _dump(list(trigger.weekdays)),
                trigger.hour,
                trigger.minute,
            ),
        )

    def list_triggers(self, routine_id: str) -> list[RoutineTrigger]:
        rows = self._all(
            "SELECT * FROM routine_triggers WHERE routine_id = ? ORDER BY hour, minute, id",
            (routine_id,),
        )
        return [_trigger(row) for row in rows]

    def delete_triggers(self, routine_id: str) -> None:
        self._execute("DELETE FROM routine_triggers WHERE routine_id = ?", (routine_id,))

    def add_step(self, step: RoutineStep) -> None:
        self._execute(
            """
            INSERT INTO routine_steps (id, trigger_id, position, type, params)
            VALUES (?, ?, ?, ?, ?)
            """,
            (step.id, step.trigger_id, step.position, step.type, _dump(step.params)),
        )

    def list_steps(self, trigger_id: str) -> list[RoutineStep]:
        rows = self._all(
            "SELECT * FROM routine_steps WHERE trigger_id = ? ORDER BY position",
            (trigger_id,),
        )
        return [_step(row) for row in rows]

    def delete_steps(self, trigger_id: str) -> None:
        self._execute("DELETE FROM routine_steps WHERE trigger_id = ?", (trigger_id,))

    def add_run(self, run: RoutineRun) -> None:
        self._execute(
            """
            INSERT INTO routine_runs (id, routine_id, started_at, outcome, error_detail)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run.id, run.routine_id, _iso(run.started_at), run.outcome, run.error_detail),
        )

    def list_runs(self, routine_id: str) -> list[RoutineRun]:
        rows = self._all(
            """
            SELECT * FROM routine_runs
            WHERE routine_id = ?
            ORDER BY started_at DESC, id DESC
            """,
            (routine_id,),
        )
        return [_run(row) for row in rows]

    def add_sensor(self, sensor: Sensor) -> None:
        self._execute(
            "INSERT INTO sensors (id, name, adapter_type, config) VALUES (?, ?, ?, ?)",
            (sensor.id, sensor.name, sensor.adapter_type, _dump(sensor.config)),
        )

    def get_sensor(self, sensor_id: str) -> Sensor | None:
        row = self._one("SELECT * FROM sensors WHERE id = ?", (sensor_id,))
        return None if row is None else _sensor(row)

    def list_sensors(self) -> list[Sensor]:
        return [_sensor(row) for row in self._all("SELECT * FROM sensors ORDER BY name, id")]

    def update_sensor(self, sensor: Sensor) -> None:
        self._execute(
            "UPDATE sensors SET name = ?, adapter_type = ?, config = ? WHERE id = ?",
            (sensor.name, sensor.adapter_type, _dump(sensor.config), sensor.id),
        )

    def delete_sensor(self, sensor_id: str) -> None:
        self._execute("DELETE FROM sensors WHERE id = ?", (sensor_id,))

    def add_reading(self, reading: Reading) -> None:
        self._execute(
            """
            INSERT INTO sensor_readings (id, sensor_id, temperature, humidity, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                reading.id,
                reading.sensor_id,
                reading.temperature_c,
                reading.humidity_pct,
                _iso(reading.recorded_at),
            ),
        )

    def list_readings(self, sensor_id: str, *, since: datetime) -> list[Reading]:
        rows = self._all(
            """
            SELECT * FROM sensor_readings
            WHERE sensor_id = ? AND recorded_at >= ?
            ORDER BY recorded_at DESC, id DESC
            """,
            (sensor_id, _iso(since)),
        )
        return [_reading(row) for row in rows]

    def delete_readings_before(self, before: datetime) -> int:
        with self._lock:
            cursor = self._connection.execute(
                "DELETE FROM sensor_readings WHERE recorded_at < ?",
                (_iso(before),),
            )
            self._connection.commit()
            return int(cursor.rowcount)

    def get_codec(self, codec_id: str) -> Codec | None:
        row = self._one("SELECT * FROM codecs WHERE id = ?", (codec_id,))
        return None if row is None else _codec(row)

    def add_codec(self, codec: Codec) -> None:
        self._execute(
            "INSERT INTO codecs (id, name, type, config) VALUES (?, ?, ?, ?)",
            (codec.id, codec.name, codec.type, _dump(codec.config)),
        )

    def add_profile(self, profile: FollowMeProfile) -> None:
        self._execute(
            """
            INSERT INTO follow_me_profiles (
                id, name, device_id, sensor_id, codec_id, interval_seconds, stale_after_seconds,
                temp_min, temp_max, activation_code_id, mode, enabled, fallback_code_id, remote_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.id,
                profile.name,
                profile.device_id,
                profile.sensor_id,
                profile.codec_id,
                profile.interval_seconds,
                profile.stale_after_seconds,
                profile.temp_min_c,
                profile.temp_max_c,
                profile.activation_code_id,
                profile.mode,
                int(profile.enabled),
                profile.fallback_code_id,
                profile.remote_id,
            ),
        )

    def delete_profile(self, profile_id: str) -> None:
        self._execute("DELETE FROM follow_me_profiles WHERE id = ?", (profile_id,))

    def update_profile_enabled(self, profile_id: str, enabled: bool) -> None:
        self._execute(
            "UPDATE follow_me_profiles SET enabled = ? WHERE id = ?",
            (int(enabled), profile_id),
        )

    def update_profile_sensor(
        self,
        profile_id: str,
        sensor_id: str,
        *,
        remote_id: str | None = None,
    ) -> None:
        self._execute(
            """
            UPDATE follow_me_profiles
            SET sensor_id = ?, remote_id = COALESCE(?, remote_id)
            WHERE id = ?
            """,
            (sensor_id, remote_id, profile_id),
        )

    def get_slot(self, routine_id: str, trigger_id: str, local_date: str) -> str | None:
        row = self._one(
            """
            SELECT outcome FROM scheduler_slots
            WHERE routine_id = ? AND trigger_id = ? AND local_date = ?
            """,
            (routine_id, trigger_id, local_date),
        )
        if row is None:
            return None
        return str(row["outcome"])

    def list_slots(self, trigger_id: str) -> dict[str, str]:
        """Every decided occurrence of one trigger, keyed by local date."""
        rows = self._all(
            "SELECT local_date, outcome FROM scheduler_slots WHERE trigger_id = ?",
            (trigger_id,),
        )
        return {str(row["local_date"]): str(row["outcome"]) for row in rows}

    def put_slot(self, routine_id: str, trigger_id: str, local_date: str, outcome: str) -> None:
        self._execute(
            """
            INSERT INTO scheduler_slots (routine_id, trigger_id, local_date, outcome)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (routine_id, trigger_id, local_date)
            DO UPDATE SET outcome = excluded.outcome
            """,
            (routine_id, trigger_id, local_date, outcome),
        )

    def list_profiles(self) -> list[FollowMeProfile]:
        rows = self._all("SELECT * FROM follow_me_profiles ORDER BY name, id")
        return [_profile(row) for row in rows]

    def latest_reading(self, sensor_id: str) -> Reading | None:
        row = self._one(
            """
            SELECT * FROM sensor_readings
            WHERE sensor_id = ?
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1
            """,
            (sensor_id,),
        )
        return None if row is None else _reading(row)

    def get_profile(self, profile_id: str) -> FollowMeProfile | None:
        row = self._one("SELECT * FROM follow_me_profiles WHERE id = ?", (profile_id,))
        return None if row is None else _profile(row)

    def add_event(self, event: Event) -> None:
        self._execute(
            """
            INSERT INTO event_log (id, logged_at, level, category, message, data)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                _iso(event.logged_at),
                event.level,
                event.category,
                event.message,
                _dump(event.data),
            ),
        )

    def list_events(self, *, limit: int, category: str | None = None) -> list[Event]:
        if category is None:
            rows = self._all(
                "SELECT * FROM event_log ORDER BY logged_at DESC, id DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = self._all(
                """
                SELECT * FROM event_log
                WHERE category = ?
                ORDER BY logged_at DESC, id DESC
                LIMIT ?
                """,
                (category, limit),
            )
        return [_event(row) for row in rows]

    def delete_events_before(self, before: datetime) -> int:
        with self._lock:
            cursor = self._connection.execute(
                "DELETE FROM event_log WHERE logged_at < ?",
                (_iso(before),),
            )
            self._connection.commit()
            return int(cursor.rowcount)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run several writes as one commit.

        A routine rewrite deletes its times and inserts the new ones. Committed
        one statement at a time, a tick or a refresh in that gap saw a routine
        with no actions, and the slot for a command already sent was lost.
        """
        if getattr(self._txn, "open", False):
            yield
            return
        with self._lock:
            self._txn.open = True
            try:
                yield
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise
            finally:
                self._txn.open = False

    def _in_transaction(self) -> bool:
        return bool(getattr(self._txn, "open", False))

    def _execute(self, sql: str, params: tuple[object, ...]) -> None:
        if self._in_transaction():
            self._connection.execute(sql, params)
            return
        with self._lock:
            self._connection.execute(sql, params)
            self._connection.commit()

    def _one(self, sql: str, params: tuple[object, ...]) -> sqlite3.Row | None:
        if self._in_transaction():
            row = self._connection.execute(sql, params).fetchone()
        else:
            with self._lock:
                row = self._connection.execute(sql, params).fetchone()
        if row is None:
            return None
        return cast("sqlite3.Row", row)

    def _all(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        if self._in_transaction():
            rows = self._connection.execute(sql, params).fetchall()
        else:
            with self._lock:
                rows = self._connection.execute(sql, params).fetchall()
        return [cast("sqlite3.Row", row) for row in rows]


def _device(row: sqlite3.Row) -> Device:
    return Device(
        id=row["id"],
        name=row["name"],
        ip=row["ip"],
        mac=row["mac"],
        model=row["model"],
        devtype=row["devtype"],
        auth_state=row["auth_state"],
        last_seen_at=_time(row["last_seen_at"]),
        created_at=_time(row["created_at"]),  # type: ignore[arg-type]
    )


def _remote(row: sqlite3.Row) -> Remote:
    keys = row.keys()
    return Remote(
        id=row["id"],
        device_id=row["device_id"],
        name=row["name"],
        icon=row["icon"],
        sort_order=row["sort_order"],
        sensor_id=row["sensor_id"] if "sensor_id" in keys else None,
        target_c=row["target_c"] if "target_c" in keys else 22,
        fan_level=row["fan_level"] if "fan_level" in keys else "auto",
        power=row["power"] if "power" in keys else "unknown",
        brand=row["brand"] if "brand" in keys else "midea",
    )


def _code(row: sqlite3.Row) -> Code:
    pulses = _load(row["pulses_us"])
    return Code(
        id=row["id"],
        remote_id=row["remote_id"],
        name=row["name"],
        frame_hex=row["frame_hex"],
        pulses_us=tuple(pulses),  # type: ignore[arg-type]
        label=row["label"],
        created_at=_time(row["created_at"]),  # type: ignore[arg-type]
    )


def _routine(row: sqlite3.Row) -> Routine:
    return Routine(
        id=row["id"],
        name=row["name"],
        enabled=bool(row["enabled"]),
        timezone=row["timezone"],
        missed_policy=row["missed_policy"],
        recover_within_minutes=row["recover_within_minutes"],
        created_at=_time(row["created_at"]),  # type: ignore[arg-type]
    )


def _trigger(row: sqlite3.Row) -> RoutineTrigger:
    days = _load(row["weekdays"])
    return RoutineTrigger(
        id=row["id"],
        routine_id=row["routine_id"],
        type=row["type"],
        weekdays=tuple(days),  # type: ignore[arg-type]
        hour=row["hour"],
        minute=row["minute"],
    )


def _step(row: sqlite3.Row) -> RoutineStep:
    params = _load(row["params"])
    return RoutineStep(
        id=row["id"],
        trigger_id=row["trigger_id"],
        position=row["position"],
        type=row["type"],
        params=params,  # type: ignore[arg-type]
    )


def _run(row: sqlite3.Row) -> RoutineRun:
    return RoutineRun(
        id=row["id"],
        routine_id=row["routine_id"],
        started_at=_time(row["started_at"]),  # type: ignore[arg-type]
        outcome=row["outcome"],
        error_detail=row["error_detail"],
    )


def _sensor(row: sqlite3.Row) -> Sensor:
    config = _load(row["config"])
    return Sensor(
        id=row["id"],
        name=row["name"],
        adapter_type=row["adapter_type"],
        config=config,  # type: ignore[arg-type]
    )


def _reading(row: sqlite3.Row) -> Reading:
    return Reading(
        id=row["id"],
        sensor_id=row["sensor_id"],
        temperature_c=row["temperature"],
        humidity_pct=row["humidity"],
        recorded_at=_time(row["recorded_at"]),  # type: ignore[arg-type]
    )


def _codec(row: sqlite3.Row) -> Codec:
    config = _load(row["config"])
    return Codec(
        id=row["id"],
        name=row["name"],
        type=row["type"],
        config=config,  # type: ignore[arg-type]
    )


def _profile(row: sqlite3.Row) -> FollowMeProfile:
    return FollowMeProfile(
        id=row["id"],
        name=row["name"],
        device_id=row["device_id"],
        sensor_id=row["sensor_id"],
        codec_id=row["codec_id"],
        interval_seconds=row["interval_seconds"],
        stale_after_seconds=row["stale_after_seconds"],
        temp_min_c=row["temp_min"],
        temp_max_c=row["temp_max"],
        activation_code_id=row["activation_code_id"],
        mode=row["mode"],
        enabled=bool(row["enabled"]),
        fallback_code_id=row["fallback_code_id"],
        remote_id=row["remote_id"],
    )


def _event(row: sqlite3.Row) -> Event:
    data = _load(row["data"])
    return Event(
        id=row["id"],
        logged_at=_time(row["logged_at"]),  # type: ignore[arg-type]
        level=row["level"],
        category=row["category"],
        message=row["message"],
        data=data,  # type: ignore[arg-type]
    )
