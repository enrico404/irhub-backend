import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.adapters.storage import Database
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
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex

NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
PACKET = encode_pulses([560, 1690])
FRAME_HEX = frame_to_hex(PACKET)
PULSES = tuple(decode_pulses(PACKET))


def _device() -> Device:
    return Device(
        id="dev-1",
        name="Soggiorno",
        ip="192.168.1.20",
        mac="aa:bb:cc:dd:ee:ff",
        model="rm4_mini",
        devtype=0x51DA,
        auth_state="authenticated",
        last_seen_at=NOW,
        created_at=NOW,
    )


def _remote() -> Remote:
    return Remote(id="rem-1", device_id="dev-1", name="Clima", icon="remote", sort_order=1)


def _code() -> Code:
    return Code(
        id="code-1",
        remote_id="rem-1",
        name="Accendi",
        frame_hex=FRAME_HEX,
        pulses_us=PULSES,
        label="24",
        created_at=NOW,
    )


def _routine() -> Routine:
    return Routine(
        id="rou-1",
        name="Giorno",
        enabled=True,
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=15,
        created_at=NOW,
    )


@pytest.fixture
def database() -> Database:
    db = Database(":memory:")
    yield db
    db.close()


def test_migration_can_run_twice(database: Database) -> None:
    database.migrate()

    assert database.get_device("dev-1") is None


def test_device_round_trip_and_reopen(tmp_path) -> None:
    path = tmp_path / "irhub.sqlite3"
    db = Database(str(path))
    db.add_device(_device())
    renamed = Device(
        id="dev-1",
        name="Camera",
        ip="192.168.1.21",
        mac="aa:bb:cc:dd:ee:ff",
        model="rm4_mini",
        devtype=0x51DA,
        auth_state="locked",
        last_seen_at=None,
        created_at=NOW,
    )
    db.update_device(renamed)
    db.close()

    again = Database(str(path))
    loaded = again.get_device("dev-1")
    assert loaded is not None
    assert loaded.name == "Camera"
    assert loaded.ip == "192.168.1.21"
    assert loaded.last_seen_at is None
    assert loaded.auth_state == "locked"
    again.close()


def test_the_chosen_fan_speed_survives_a_reopen(tmp_path) -> None:
    path = tmp_path / "irhub.sqlite3"
    db = Database(str(path))
    db.add_device(_device())
    db.add_remote(_remote())
    for level in ("3", "auto"):
        saved = Remote(
            id="rem-1",
            device_id="dev-1",
            name="Clima",
            icon="remote",
            sort_order=1,
            fan_level=level,
        )
        db.update_remote(saved)
        assert db.get_remote("rem-1").fan_level == level  # type: ignore[union-attr]
    db.close()

    again = Database(str(path))
    loaded = again.get_remote("rem-1")
    assert loaded is not None
    assert loaded.fan_level == "auto"
    again.close()


def test_deleting_a_device_removes_its_remote_and_codes(database: Database) -> None:
    database.add_device(_device())
    database.add_remote(_remote())
    database.add_code(_code())

    database.delete_device("dev-1")

    assert database.get_remote("rem-1") is None
    assert database.get_code("code-1") is None


def test_code_without_a_remote_is_rejected(database: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        database.add_code(_code())


def test_routine_schedule_round_trip(database: Database) -> None:
    database.add_routine(_routine())
    database.add_trigger(
        RoutineTrigger(
            id="trg-1",
            routine_id="rou-1",
            type="time",
            weekdays=(5, 1),
            hour=12,
            minute=0,
        )
    )
    database.add_step(
        RoutineStep(
            id="step-1",
            trigger_id="trg-1",
            position=0,
            type="send_code",
            params={"code_id": "code-1"},
        )
    )
    database.add_run(
        RoutineRun(
            id="run-1",
            routine_id="rou-1",
            started_at=NOW,
            outcome="failed",
            error_detail="device offline",
        )
    )

    trigger = database.list_triggers("rou-1")[0]
    step = database.list_steps(trigger.id)[0]
    run = database.list_runs("rou-1")[0]

    assert trigger.weekdays == (1, 5)
    assert step.params == {"code_id": "code-1"}
    assert run.error_detail == "device offline"
    assert database.list_routines()[0].timezone == "Europe/Rome"


def test_sensor_reading_window(database: Database) -> None:
    database.add_sensor(
        Sensor(id="sen-1", name="Soggiorno", adapter_type="manual", config={"value_c": 21.5})
    )
    database.add_reading(
        Reading(
            id="old",
            sensor_id="sen-1",
            temperature_c=10,
            humidity_pct=None,
            recorded_at=NOW - timedelta(days=2),
        )
    )
    database.add_reading(
        Reading(
            id="new",
            sensor_id="sen-1",
            temperature_c=21.5,
            humidity_pct=40,
            recorded_at=NOW,
        )
    )

    found = database.list_readings("sen-1", since=NOW - timedelta(hours=24))

    assert [item.id for item in found] == ["new"]
    assert found[0].humidity_pct == 40


def test_follow_me_profile_round_trip(database: Database) -> None:
    database.add_device(_device())
    database.add_sensor(Sensor(id="sen-1", name="Soggiorno", adapter_type="push", config={}))
    database.add_codec(Codec(id="cod-1", name="Tabella", type="lookup_table", config={"rows": []}))
    database.add_profile(
        FollowMeProfile(
            id="pro-1",
            name="I FEEL",
            device_id="dev-1",
            sensor_id="sen-1",
            codec_id="cod-1",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="dry_run",
            enabled=True,
        )
    )

    loaded = database.get_profile("pro-1")

    assert loaded is not None
    assert loaded.mode == "dry_run"
    assert loaded.enabled is True
    assert loaded.interval_seconds == 180


def test_events_are_listed_newest_first(database: Database) -> None:
    database.add_event(
        Event(
            id="evt-1",
            logged_at=NOW,
            level="INFO",
            category="device",
            message="online",
            data={"device_id": "dev-1"},
        )
    )
    database.add_event(
        Event(
            id="evt-2",
            logged_at=NOW + timedelta(seconds=1),
            level="ERROR",
            category="device",
            message="offline",
            data={},
        )
    )

    events = database.list_events(limit=10, category="device")

    assert [event.id for event in events] == ["evt-2", "evt-1"]
    assert events[1].data == {"device_id": "dev-1"}
