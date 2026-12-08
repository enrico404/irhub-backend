from datetime import UTC, datetime, timedelta

import pytest

from app.domain.clock import SystemClock
from app.domain.errors import ValidationError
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


def _device(**overrides: object) -> Device:
    values: dict[str, object] = {
        "id": "dev-1",
        "name": "Soggiorno",
        "ip": "192.168.1.20",
        "mac": "aa:bb:cc:dd:ee:ff",
        "model": "rm4_mini",
        "devtype": 0x51DA,
        "auth_state": "authenticated",
        "last_seen_at": NOW,
        "created_at": NOW,
    }
    values.update(overrides)
    return Device(**values)  # type: ignore[arg-type]


def test_device_canonicalizes_name_ip_and_mac() -> None:
    device = _device(name="  Soggiorno  ", ip="192.168.1.20", mac="AA-BB-CC-DD-EE-FF")

    assert device.name == "Soggiorno"
    assert device.ip == "192.168.1.20"
    assert device.mac == "aa:bb:cc:dd:ee:ff"


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "   "},
        {"ip": "192.168.1"},
        {"ip": "192.168.001.20"},
        {"ip": "2001:db8::1"},
        {"mac": "aa:bb:cc:dd:ee"},
        {"model": "rm4_pro"},
        {"devtype": -1},
        {"devtype": 65536},
        {"auth_state": "cloud"},
        {"created_at": datetime(2026, 12, 2, 8, 0)},
        {"last_seen_at": datetime(2026, 12, 2, 8, 0)},
        {"id": ""},
    ],
)
def test_device_rejects_invalid_fields(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as caught:
        _device(**overrides)

    assert caught.value.translation_key.startswith("errors.")


def test_remote_rejects_a_blank_name_and_a_negative_order() -> None:
    remote = Remote(id="rem-1", device_id="dev-1", name="Clima", icon="remote", sort_order=0)
    assert remote.name == "Clima"

    with pytest.raises(ValidationError):
        Remote(id="rem-1", device_id="dev-1", name=" ", icon="remote", sort_order=0)
    with pytest.raises(ValidationError):
        Remote(id="rem-1", device_id="dev-1", name="Clima", icon="remote", sort_order=-1)


def test_code_stores_canonical_hex_and_rejects_a_pulse_mismatch() -> None:
    code = Code(
        id="code-1",
        remote_id="rem-1",
        name="Accendi",
        frame_hex=FRAME_HEX.upper(),
        pulses_us=PULSES,
        label="  ",
        created_at=NOW,
    )

    assert code.frame_hex == FRAME_HEX
    assert code.label is None

    with pytest.raises(ValidationError):
        Code(
            id="code-1",
            remote_id="rem-1",
            name="Accendi",
            frame_hex=FRAME_HEX,
            pulses_us=(1, 2),
            label=None,
            created_at=NOW,
        )


def test_routine_accepts_rome_and_rejects_an_unknown_timezone() -> None:
    routine = Routine(
        id="rou-1",
        name="Giorno",
        enabled=True,
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=15,
        created_at=NOW,
    )

    assert routine.timezone == "Europe/Rome"
    assert routine.recover_within_minutes == 15

    with pytest.raises(ValidationError):
        Routine(
            id="rou-1",
            name="Giorno",
            enabled=True,
            timezone="Not/AZone",
            missed_policy="skip",
            recover_within_minutes=None,
            created_at=NOW,
        )


def test_skip_policy_cannot_carry_a_recovery_window() -> None:
    with pytest.raises(ValidationError):
        Routine(
            id="rou-1",
            name="Giorno",
            enabled=True,
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=15,
            created_at=NOW,
        )


def test_trigger_sorts_weekdays_and_rejects_an_empty_set() -> None:
    trigger = RoutineTrigger(
        id="trg-1",
        routine_id="rou-1",
        type="time",
        weekdays=(5, 1, 3),
        hour=12,
        minute=0,
    )

    assert trigger.weekdays == (1, 3, 5)

    with pytest.raises(ValidationError):
        RoutineTrigger(
            id="trg-1",
            routine_id="rou-1",
            type="time",
            weekdays=(),
            hour=12,
            minute=0,
        )


@pytest.mark.parametrize(
    ("step_type", "params"),
    [
        ("send_code", {"code_id": "code-1"}),
        ("wait", {"seconds": 5}),
        ("follow_me_enable", {"profile_id": "pro-1"}),
        ("follow_me_disable", {"profile_id": "pro-1"}),
        ("send_code_name", {"remote_id": "rem-1", "name": "power"}),
        ("climate_temp", {"remote_id": "rem-1", "temperature_c": 22}),
    ],
)
def test_routine_steps_accept_known_parameter_shapes(
    step_type: str, params: dict[str, object]
) -> None:
    step = RoutineStep(
        id="step-1",
        trigger_id="trg-1",
        position=0,
        type=step_type,  # type: ignore[arg-type]
        params=params,
    )

    assert step.params == params


@pytest.mark.parametrize("temperature", [15, 31, True, 22.5])
def test_a_climate_step_only_accepts_a_degree_it_can_send(temperature: object) -> None:
    with pytest.raises(ValidationError):
        RoutineStep(
            id="step-1",
            trigger_id="trg-1",
            position=0,
            type="climate_temp",
            params={"remote_id": "rem-1", "temperature_c": temperature},
        )


def test_a_stored_16_degree_step_loads_as_the_nearest_sendable_degree() -> None:
    step = RoutineStep(
        id="step-1",
        trigger_id="trg-1",
        position=0,
        type="climate_temp",
        params={"remote_id": "rem-1", "temperature_c": 16},
    )

    assert step.params["temperature_c"] == 17


def test_a_named_code_step_needs_a_remote_and_a_name() -> None:
    with pytest.raises(ValidationError):
        RoutineStep(
            id="step-1",
            trigger_id="trg-1",
            position=0,
            type="send_code_name",
            params={"remote_id": "rem-1"},
        )
    with pytest.raises(ValidationError):
        RoutineStep(
            id="step-1",
            trigger_id="trg-1",
            position=0,
            type="send_code_name",
            params={"remote_id": "rem-1", "name": "  "},
        )


def test_routine_step_rejects_unknown_parameters() -> None:
    with pytest.raises(ValidationError):
        RoutineStep(
            id="step-1",
            trigger_id="trg-1",
            position=0,
            type="wait",
            params={"seconds": True},
        )


def test_sensor_copies_configuration() -> None:
    raw = {"url": "http://sensor.local/state", "temperature_path": "temp"}
    sensor = Sensor(id="sen-1", name="Soggiorno", adapter_type="http_json", config=raw)
    raw["url"] = "changed"

    assert sensor.config["url"] == "http://sensor.local/state"

    with pytest.raises(ValidationError):
        Sensor(id="sen-1", name="Soggiorno", adapter_type="zigbee", config={})


def test_reading_rejects_a_non_finite_temperature_and_humidity_out_of_range() -> None:
    with pytest.raises(ValidationError):
        Reading(
            id="read-1",
            sensor_id="sen-1",
            temperature_c=float("nan"),
            humidity_pct=None,
            recorded_at=NOW,
        )
    with pytest.raises(ValidationError):
        Reading(
            id="read-1",
            sensor_id="sen-1",
            temperature_c=21.5,
            humidity_pct=101,
            recorded_at=NOW,
        )


def test_codec_rejects_an_unknown_type() -> None:
    codec = Codec(id="cod-1", name="Tabella", type="lookup_table", config={"rows": []})
    assert codec.type == "lookup_table"

    with pytest.raises(ValidationError):
        Codec(id="cod-1", name="Tabella", type="brand", config={})


def test_follow_me_interval_is_limited_to_one_through_ten_minutes() -> None:
    profile = FollowMeProfile(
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
        enabled=False,
    )

    assert profile.interval_seconds == 180

    with pytest.raises(ValidationError):
        FollowMeProfile(
            id="pro-1",
            name="I FEEL",
            device_id="dev-1",
            sensor_id="sen-1",
            codec_id="cod-1",
            interval_seconds=59,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="live",
            enabled=True,
        )


def test_event_copies_data_and_requires_a_message() -> None:
    raw = {"frame": FRAME_HEX}
    event = Event(
        id="evt-1",
        logged_at=NOW,
        level="INFO",
        category="follow_me",
        message="sent",
        data=raw,
    )
    raw["frame"] = "changed"

    assert event.data["frame"] == FRAME_HEX

    with pytest.raises(ValidationError):
        Event(
            id="evt-1",
            logged_at=NOW,
            level="INFO",
            category="follow_me",
            message=" ",
            data={},
        )


def test_run_requires_an_error_detail_when_it_failed() -> None:
    ok = RoutineRun(
        id="run-1",
        routine_id="rou-1",
        started_at=NOW,
        outcome="success",
        error_detail=None,
    )
    assert ok.outcome == "success"

    with pytest.raises(ValidationError):
        RoutineRun(
            id="run-1",
            routine_id="rou-1",
            started_at=NOW,
            outcome="failed",
            error_detail=None,
        )


def test_system_clock_returns_an_aware_utc_instant() -> None:
    instant = SystemClock().now()

    assert instant.tzinfo is not None
    assert instant.utcoffset() == timedelta(0)
