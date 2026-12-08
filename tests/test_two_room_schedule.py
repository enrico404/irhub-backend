"""Two air conditioners, two Broadlinks, weekday and weekend schedules.

Nothing here transmits infrared. Sends are recorded in memory, the same way the
scheduler calls them in production.
"""

import threading
import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.adapters.drivers.fake import FakeDevice, FakeDriver
from app.adapters.storage import Database
from app.domain.errors import ValidationError
from app.domain.records import Code, Codec, Device, FollowMeProfile, Remote, Sensor
from app.domain.settings import settings_from_mapping
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex
from app.main import create_app
from app.services.follow_me import FollowMeEngine
from app.services.scheduler import Scheduler, StepDraft, TriggerDraft

ROME = ZoneInfo("Europe/Rome")

SALA = "sala-ac"
CAMERA = "camera-ac"
SALA_FOLLOW = "sala-follow"
CAMERA_FOLLOW = "camera-follow"
WORKDAYS = (0, 1, 2, 3, 4)
WEEKEND = (5, 6)
EVERY_DAY = (0, 1, 2, 3, 4, 5, 6)
# 2026-12-04 Friday, 05 Saturday, 06 Sunday, 07 Monday. Monday is weekday 0.
FRIDAY = (2026, 12, 4)
SATURDAY = (2026, 12, 5)
SUNDAY = (2026, 12, 6)
MONDAY = (2026, 12, 7)


class Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 6, 7, 0, tzinfo=UTC)


class Signals:
    """The infrared the scheduler asked to send. No radio, no Broadlink."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.fail_remote: str | None = None

    def send(self, code_id: str) -> None:
        self.calls.append(("code", code_id, None))

    def send_named(self, remote_id: str, name: str) -> None:
        self._guard(remote_id)
        self.calls.append(("button", remote_id, name))

    def send_temperature(self, remote_id: str, temperature_c: int) -> None:
        self._guard(remote_id)
        self.calls.append(("temp", remote_id, temperature_c))

    def step_temperature(self, remote_id: str, delta_c: int) -> int:
        self._guard(remote_id)
        self.calls.append(("step", remote_id, delta_c))
        return 21

    def enable(self, profile_id: str) -> None:
        self.calls.append(("enable", profile_id, None))

    def disable(self, profile_id: str) -> None:
        self.calls.append(("disable", profile_id, None))

    def activate(self, profile_id: str) -> None:
        self.calls.append(("activate", profile_id, None))

    def wait(self, seconds: int) -> None:
        self.calls.append(("wait", str(seconds), None))

    def _guard(self, remote_id: str) -> None:
        if remote_id == self.fail_remote:
            raise RuntimeError(f"{remote_id} offline")


def test_sunday_is_not_a_weekday() -> None:
    assert date(2026, 12, 6).weekday() == 6
    assert date(2026, 12, 7).weekday() == 0
    assert date(2026, 12, 5).weekday() == 5


def test_sunday_morning_does_not_stop_the_weekend_room() -> None:
    """Sala stays on all Sunday. Camera, scheduled every day, stops at 08:00."""
    signals, scheduler = _programmed()

    assert _fired(scheduler, signals, SUNDAY, 6, 30) == [
        ("temp", CAMERA, 19),
        ("enable", CAMERA_FOLLOW, None),
        ("activate", CAMERA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, SUNDAY, 7, 30) == [
        ("temp", SALA, 20),
        ("enable", SALA_FOLLOW, None),
        ("activate", SALA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, SUNDAY, 8, 0) == [
        ("button", CAMERA, "off"),
    ]
    assert _fired(scheduler, signals, SUNDAY, 8, 1) == []
    sala = _routine(scheduler, "Programmazione festivi sala")
    camera = _routine(scheduler, "Programmazione camera sera")
    assert scheduler.next_run(sala, now=_rome(2026, 12, 6, 8, 1)) == _rome(2026, 12, 6, 21, 0)
    assert scheduler.next_run(camera, now=_rome(2026, 12, 6, 8, 1)) == _rome(2026, 12, 6, 20, 0)


def test_a_late_sunday_tick_does_not_borrow_friday() -> None:
    """Friday's 08:00 is not still due on Sunday, even if the hub was off all weekend."""
    signals, scheduler = _programmed()

    assert _fired(scheduler, signals, SUNDAY, 8, 6) == []
    runs = scheduler.runs(_routine(scheduler, "Programmazione mattina sala").id)
    assert [run.outcome for run in runs] == []


def test_saturday_uses_the_weekend_program_only() -> None:
    signals, scheduler = _programmed()

    assert _fired(scheduler, signals, SATURDAY, 6, 15) == []
    assert _fired(scheduler, signals, SATURDAY, 7, 30) == [
        ("temp", SALA, 20),
        ("enable", SALA_FOLLOW, None),
        ("activate", SALA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, SATURDAY, 8, 0) == [("button", CAMERA, "off")]
    assert _fired(scheduler, signals, SATURDAY, 12, 0) == []
    assert _fired(scheduler, signals, SATURDAY, 21, 0) == [("button", SALA, "off")]


def test_monday_runs_both_rooms_without_mixing_their_signals() -> None:
    signals, scheduler = _programmed()

    assert _fired(scheduler, signals, MONDAY, 6, 15) == [
        ("temp", SALA, 20),
        ("enable", SALA_FOLLOW, None),
        ("activate", SALA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, MONDAY, 6, 30) == [
        ("temp", CAMERA, 19),
        ("enable", CAMERA_FOLLOW, None),
        ("activate", CAMERA_FOLLOW, None),
    ]
    assert sorted(_fired(scheduler, signals, MONDAY, 8, 0)) == [
        ("button", CAMERA, "off"),
        ("button", SALA, "off"),
    ]
    assert _fired(scheduler, signals, MONDAY, 12, 0) == [
        ("temp", SALA, 20),
        ("enable", SALA_FOLLOW, None),
        ("activate", SALA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, MONDAY, 20, 0) == [
        ("temp", CAMERA, 19),
        ("enable", CAMERA_FOLLOW, None),
        ("activate", CAMERA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, MONDAY, 21, 0) == [("button", SALA, "off")]
    assert _fired(scheduler, signals, MONDAY, 23, 0) == [("button", CAMERA, "off")]


def test_friday_evening_stops_only_the_room_that_asked() -> None:
    signals, scheduler = _programmed()

    assert _fired(scheduler, signals, FRIDAY, 20, 0) == [
        ("temp", CAMERA, 19),
        ("enable", CAMERA_FOLLOW, None),
        ("activate", CAMERA_FOLLOW, None),
    ]
    assert _fired(scheduler, signals, FRIDAY, 21, 0) == [("button", SALA, "off")]
    assert _fired(scheduler, signals, FRIDAY, 23, 0) == [("button", CAMERA, "off")]


def test_one_room_offline_does_not_cancel_the_other() -> None:
    signals, scheduler = _programmed()
    signals.fail_remote = SALA

    runs = scheduler.tick(_rome(2026, 12, 7, 8, 0))

    assert ("button", CAMERA, "off") in signals.calls
    assert ("button", SALA, "off") not in signals.calls
    named = {scheduler.routine(run.routine_id).name: run.outcome for run in runs}
    assert named["Programmazione mattina sala"] == "failed"
    assert named["Programmazione camera mattina"] == "success"


def test_a_rejected_edit_keeps_the_saved_routine() -> None:
    """A bad temperature must not wipe the steps and then report a silent success."""
    signals, scheduler = _programmed()
    routine = _routine(scheduler, "Programmazione festivi sala")
    assert _fired(scheduler, signals, SUNDAY, 7, 30) == [
        ("temp", SALA, 20),
        ("enable", SALA_FOLLOW, None),
        ("activate", SALA_FOLLOW, None),
    ]
    before = [(step.type, step.params) for step in scheduler.steps(routine.id)]

    with pytest.raises(ValidationError):
        scheduler.update_routine(
            routine.id,
            name=routine.name,
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            triggers=[
                TriggerDraft(
                    weekdays=WEEKEND,
                    hour=7,
                    minute=30,
                    steps=[
                        StepDraft(
                            type="climate_temp",
                            params={"remote_id": SALA, "temperature_c": 20.5},
                        )
                    ],
                )
            ],
        )

    assert [(step.type, step.params) for step in scheduler.steps(routine.id)] == before
    assert _fired(scheduler, signals, SUNDAY, 7, 31) == []


def test_a_rejected_new_routine_is_not_stored() -> None:
    _signals, scheduler = _programmed()
    before = len(scheduler.list_routines())

    with pytest.raises(ValidationError):
        scheduler.add_routine(
            name="Orario impossibile",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=WORKDAYS,
                    hour=24,
                    minute=0,
                    steps=_off(SALA),
                )
            ],
        )

    assert len(scheduler.list_routines()) == before


def test_a_failed_activation_turns_follow_me_back_off() -> None:
    database = _database()
    engine = FollowMeEngine(
        database=database,
        send=lambda _device_id, _frame: None,
        clock=Clock(),
    )

    def activate(_profile_id: str) -> None:
        raise RuntimeError("blaster unreachable")

    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=engine.engage,
        disable=lambda profile_id: engine.set_enabled(profile_id, False),
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        activate=activate,
    )
    scheduler.add_routine(
        name="Accendi sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(weekdays=WEEKEND, hour=7, minute=30, steps=_on(SALA, 20, SALA_FOLLOW))
        ],
    )

    runs = scheduler.tick(_rome(*SUNDAY, 7, 30))

    assert [run.outcome for run in runs] == ["failed"]
    profile = database.get_profile(SALA_FOLLOW)
    assert profile is not None and profile.enabled is False


def test_a_failed_activation_leaves_an_already_following_room_on() -> None:
    database = _database()
    database.update_profile_enabled(SALA_FOLLOW, True)
    engine = FollowMeEngine(
        database=database,
        send=lambda _device_id, _frame: None,
        clock=Clock(),
    )

    def activate(_profile_id: str) -> None:
        raise RuntimeError("device busy")

    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=engine.engage,
        disable=lambda profile_id: engine.set_enabled(profile_id, False),
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        activate=activate,
    )
    scheduler.add_routine(
        name="Riconferma sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(weekdays=WORKDAYS, hour=12, minute=0, steps=_on(SALA, 20, SALA_FOLLOW))
        ],
    )

    runs = scheduler.tick(_rome(*MONDAY, 12, 0))

    assert [run.outcome for run in runs] == ["failed"]
    profile = database.get_profile(SALA_FOLLOW)
    assert profile is not None and profile.enabled is True


def test_one_time_can_stop_both_rooms() -> None:
    _signals, scheduler = _programmed()

    scheduler.add_routine(
        name="Notte tutta la casa",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=EVERY_DAY,
                hour=23,
                minute=50,
                steps=[
                    *_off(SALA),
                    *_off(CAMERA),
                    StepDraft(type="follow_me_disable", params={"profile_id": SALA_FOLLOW}),
                    StepDraft(type="follow_me_disable", params={"profile_id": CAMERA_FOLLOW}),
                ],
            )
        ],
    )


def test_widening_the_days_does_not_repeat_today() -> None:
    signals, scheduler = _programmed()
    assert ("button", SALA, "off") in _fired(scheduler, signals, MONDAY, 8, 0)
    routine = _routine(scheduler, "Programmazione mattina sala")

    scheduler.update_routine(
        routine.id,
        name=routine.name,
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4, 5),
                hour=6,
                minute=15,
                steps=_on(SALA, 20, SALA_FOLLOW),
            ),
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4, 5),
                hour=8,
                minute=0,
                steps=_off(SALA),
            ),
        ],
    )

    assert ("button", SALA, "off") not in _fired(scheduler, signals, MONDAY, 8, 3)


def test_two_actions_at_the_same_minute_are_not_repeated_by_a_save() -> None:
    database = _database()
    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=signals.enable,
        disable=signals.disable,
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        step_temperature=signals.step_temperature,
        activate=signals.activate,
    )
    triggers = [
        TriggerDraft(weekdays=WORKDAYS, hour=8, minute=0, steps=_off(SALA)),
        TriggerDraft(weekdays=WORKDAYS, hour=8, minute=0, steps=_off(CAMERA)),
    ]
    scheduler.add_routine(
        name="Spegni entrambi alle otto",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=triggers,
    )
    assert sorted(_fired(scheduler, signals, MONDAY, 8, 0)) == [
        ("button", CAMERA, "off"),
        ("button", SALA, "off"),
    ]
    routine = _routine(scheduler, "Spegni entrambi alle otto")

    scheduler.update_routine(
        routine.id,
        name=routine.name,
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        triggers=triggers,
    )

    assert _fired(scheduler, signals, MONDAY, 8, 3) == []


def test_saving_while_the_signal_goes_out_does_not_send_it_again() -> None:
    database = _database()
    signals = Signals()
    started = threading.Event()
    entered = threading.Event()
    finished = threading.Event()
    overlap = {"save_finished_during_send": False}

    def send_temperature(remote_id: str, temperature_c: int) -> None:
        signals.send_temperature(remote_id, temperature_c)
        started.set()
        entered.wait(2)
        time.sleep(0.05)
        overlap["save_finished_during_send"] = finished.is_set()

    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=signals.enable,
        disable=signals.disable,
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=send_temperature,
        activate=signals.activate,
    )
    triggers = [TriggerDraft(weekdays=WEEKEND, hour=7, minute=30, steps=_on(SALA, 20, SALA_FOLLOW))]
    saved = scheduler.add_routine(
        name="Programmazione festivi sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=triggers,
    )

    def editor() -> None:
        started.wait(2)
        entered.set()
        scheduler.update_routine(
            saved.id,
            name=saved.name,
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            triggers=triggers,
        )
        finished.set()

    worker = threading.Thread(target=editor)
    worker.start()
    runs = scheduler.tick(_rome(*SUNDAY, 7, 30))
    worker.join(2)

    assert not worker.is_alive()
    assert overlap["save_finished_during_send"] is False
    assert [run.outcome for run in runs] == ["success"]
    assert signals.calls.count(("temp", SALA, 20)) == 1
    scheduler.tick(_rome(*SUNDAY, 7, 31))
    assert signals.calls.count(("temp", SALA, 20)) == 1


def test_a_broken_save_leaves_the_previous_routine_intact() -> None:
    database = _database()
    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=signals.enable,
        disable=signals.disable,
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        activate=signals.activate,
    )
    _add(
        scheduler,
        "Programmazione mattina sala",
        WORKDAYS,
        [(6, 15, _on(SALA, 20, SALA_FOLLOW)), (8, 0, _off(SALA))],
    )
    routine = _routine(scheduler, "Programmazione mattina sala")
    before = [(step.type, dict(step.params)) for step in scheduler.steps(routine.id)]
    original = database.add_step
    seen = {"n": 0}

    def add_step(step: object) -> None:
        seen["n"] += 1
        if seen["n"] == 2:
            raise RuntimeError("disk full")
        original(step)  # type: ignore[arg-type]

    database.add_step = add_step  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="disk full"):
        scheduler.update_routine(
            routine.id,
            name=routine.name,
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            triggers=[
                TriggerDraft(
                    weekdays=WORKDAYS, hour=6, minute=15, steps=_on(SALA, 20, SALA_FOLLOW)
                ),
                TriggerDraft(weekdays=WORKDAYS, hour=8, minute=0, steps=_off(SALA)),
            ],
        )

    after = [(step.type, dict(step.params)) for step in scheduler.steps(routine.id)]
    assert after == before


def test_a_legacy_row_saved_at_16_degrees_sends_17() -> None:
    database = _database()
    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=signals.enable,
        disable=signals.disable,
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        activate=signals.activate,
    )
    scheduler.add_routine(
        name="Sedici gradi",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(weekdays=WEEKEND, hour=7, minute=30, steps=_on(SALA, 20, SALA_FOLLOW))
        ],
    )
    database._execute(
        "UPDATE routine_steps SET params = replace(params, ?, ?) WHERE type = ?",
        ('"temperature_c":20', '"temperature_c":16', "climate_temp"),
    )

    scheduler.tick(_rome(*SUNDAY, 7, 30))

    assert ("temp", SALA, 17) in signals.calls
    assert ("temp", SALA, 16) not in signals.calls


def test_the_running_app_sends_sunday_to_the_sala_blaster_only() -> None:
    """The object create_app builds must engage sala without touching camera.

    Replacing engage with set_enabled fails this: a second profile is already
    on the sala Broadlink, which is how Sunday's follow step died in production.
    """
    database = _database()
    database.add_profile(
        FollowMeProfile(
            id="sala-stale",
            name="Segui Condizionatore Sala vecchio",
            device_id="sala-device",
            sensor_id="sala-sensor",
            codec_id="codec",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="live",
            enabled=False,
            remote_id=SALA,
        )
    )
    database.update_profile_enabled("sala-stale", True)
    database.update_profile_enabled(CAMERA_FOLLOW, True)
    driver = FakeDriver(
        [
            FakeDevice(
                ip="192.168.1.125",
                mac="ec:0b:ae:a3:43:64",
                devtype=0x51DA,
                name="Remote Sala",
            ),
            FakeDevice(
                ip="192.168.1.175",
                mac="e8:16:56:b7:9b:e5",
                devtype=0x51DA,
                name="Remote Camera",
            ),
        ]
    )
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret", "BROADLINK_DRIVER": "fake"}),
        database=database,
        driver=driver,
    )
    app.state.scheduler.add_routine(
        name="Programmazione festivi sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(weekdays=WEEKEND, hour=7, minute=30, steps=_on(SALA, 20, SALA_FOLLOW))
        ],
    )

    runs = app.state.scheduler.tick(_rome(*SUNDAY, 7, 30))

    assert [run.outcome for run in runs] == ["success"]
    sala = database.get_profile(SALA_FOLLOW)
    stale = database.get_profile("sala-stale")
    camera = database.get_profile(CAMERA_FOLLOW)
    assert sala is not None and sala.enabled is True
    assert stale is not None and stale.enabled is False
    assert camera is not None and camera.enabled is True
    assert {mac for mac, _frame in driver.sent} == {"ec:0b:ae:a3:43:64"}


def test_a_relative_step_stays_on_the_room_that_asked() -> None:
    signals, scheduler = _programmed()
    scheduler.add_routine(
        name="Un grado sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=EVERY_DAY,
                hour=9,
                minute=0,
                steps=[StepDraft(type="climate_step", params={"remote_id": SALA, "delta_c": 1})],
            )
        ],
    )

    assert _fired(scheduler, signals, SUNDAY, 9, 0) == [("step", SALA, 1)]


def test_a_routine_cannot_follow_the_other_room() -> None:
    _signals, scheduler = _programmed()

    with pytest.raises(ValidationError) as caught:
        scheduler.add_routine(
            name="Sala che segue la camera",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=WORKDAYS,
                    hour=7,
                    minute=0,
                    steps=[
                        StepDraft(
                            type="climate_temp",
                            params={"remote_id": SALA, "temperature_c": 20},
                        ),
                        StepDraft(
                            type="follow_me_enable",
                            params={"profile_id": CAMERA_FOLLOW},
                        ),
                    ],
                )
            ],
        )

    assert caught.value.translation_key == "errors.routine.room"


def test_a_schedule_engages_follow_me_when_another_profile_is_already_on() -> None:
    """The temperature must still go out, and this profile becomes the active one.

    Production failed the whole slot after the frame was sent, because a second
    profile on the same Broadlink was already enabled.
    """
    database = _database()
    sent: list[tuple[str, bytes]] = []
    engine = FollowMeEngine(
        database=database,
        send=lambda device_id, frame: sent.append((device_id, frame)),
        clock=Clock(),
    )
    stale = database.get_profile(SALA_FOLLOW)
    assert stale is not None
    database.update_profile_enabled(stale.id, True)
    database.update_profile_enabled(CAMERA_FOLLOW, True)
    duplicate = FollowMeProfile(
        id="sala-duplicate",
        name="Segui Condizionatore Sala vecchio",
        device_id="sala-device",
        sensor_id="sala-sensor",
        codec_id="codec",
        interval_seconds=180,
        stale_after_seconds=900,
        temp_min_c=-10,
        temp_max_c=50,
        activation_code_id=None,
        mode="dry_run",
        enabled=False,
        remote_id=SALA,
    )
    database.add_profile(duplicate)
    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=engine.engage,
        disable=lambda profile_id: engine.set_enabled(profile_id, False),
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        activate=signals.activate,
    )
    scheduler.add_routine(
        name="Accendi sala",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=WEEKEND,
                hour=7,
                minute=30,
                steps=[
                    StepDraft(
                        type="climate_temp",
                        params={"remote_id": SALA, "temperature_c": 20},
                    ),
                    StepDraft(
                        type="follow_me_enable",
                        params={"profile_id": duplicate.id},
                    ),
                ],
            )
        ],
    )

    runs = scheduler.tick(_rome(2026, 12, 6, 7, 30))

    assert [run.outcome for run in runs] == ["success"]
    assert signals.calls == [
        ("temp", SALA, 20),
        ("activate", duplicate.id, None),
    ]
    enabled = database.get_profile(duplicate.id)
    previous = database.get_profile(SALA_FOLLOW)
    assert enabled is not None and enabled.enabled is True
    assert previous is not None and previous.enabled is False
    camera = database.get_profile(CAMERA_FOLLOW)
    assert camera is not None and camera.enabled is True
    assert sent == []


def _rome(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ROME)


def _fired(
    scheduler: Scheduler,
    signals: Signals,
    day: tuple[int, int, int],
    hour: int,
    minute: int,
) -> list[tuple[str, str, object]]:
    signals.calls.clear()
    scheduler.tick(_rome(day[0], day[1], day[2], hour, minute))
    return list(signals.calls)


def _programmed() -> tuple[Signals, Scheduler]:
    database = _database()
    signals = Signals()
    scheduler = Scheduler(
        database=database,
        send=signals.send,
        enable=signals.enable,
        disable=signals.disable,
        wait=signals.wait,
        clock=Clock(),
        send_named=signals.send_named,
        send_temperature=signals.send_temperature,
        step_temperature=signals.step_temperature,
        activate=signals.activate,
    )
    _add(
        scheduler,
        "Programmazione mattina sala",
        WORKDAYS,
        [
            (6, 15, _on(SALA, 20, SALA_FOLLOW)),
            (8, 0, _off(SALA)),
        ],
    )
    _add(
        scheduler,
        "Programmazione pomeriggio sala",
        WORKDAYS,
        [
            (12, 0, _on(SALA, 20, SALA_FOLLOW)),
            (21, 0, _off(SALA)),
        ],
    )
    _add(
        scheduler,
        "Programmazione festivi sala",
        WEEKEND,
        [
            (7, 30, _on(SALA, 20, SALA_FOLLOW)),
            (21, 0, _off(SALA)),
        ],
    )
    _add(
        scheduler,
        "Programmazione camera mattina",
        EVERY_DAY,
        [
            (6, 30, _on(CAMERA, 19, CAMERA_FOLLOW)),
            (8, 0, _off(CAMERA)),
        ],
    )
    _add(
        scheduler,
        "Programmazione camera sera",
        EVERY_DAY,
        [
            (20, 0, _on(CAMERA, 19, CAMERA_FOLLOW)),
            (23, 0, _off(CAMERA)),
        ],
    )
    return signals, scheduler


def _on(remote_id: str, temperature: int, profile_id: str) -> list[StepDraft]:
    return [
        StepDraft(
            type="climate_temp",
            params={"remote_id": remote_id, "temperature_c": temperature},
        ),
        StepDraft(type="follow_me_enable", params={"profile_id": profile_id}),
    ]


def _off(remote_id: str) -> list[StepDraft]:
    return [StepDraft(type="send_code_name", params={"remote_id": remote_id, "name": "off"})]


def _add(
    scheduler: Scheduler,
    name: str,
    days: tuple[int, ...],
    times: list[tuple[int, int, list[StepDraft]]],
) -> None:
    scheduler.add_routine(
        name=name,
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(weekdays=days, hour=hour, minute=minute, steps=steps)
            for hour, minute, steps in times
        ],
    )


def _routine(scheduler: Scheduler, name: str):
    found = [routine for routine in scheduler.list_routines() if routine.name == name]
    assert len(found) == 1
    return found[0]


def _database() -> Database:
    database = Database(":memory:")
    created = datetime(2026, 12, 1, tzinfo=UTC)
    for device_id, name, ip, mac in (
        ("sala-device", "Remote Sala", "192.168.1.125", "ec:0b:ae:a3:43:64"),
        ("camera-device", "Remote Camera", "192.168.1.175", "e8:16:56:b7:9b:e5"),
    ):
        database.add_device(
            Device(
                id=device_id,
                name=name,
                ip=ip,
                mac=mac,
                model="rm4_mini",
                devtype=0x51DA,
                auth_state="authenticated",
                last_seen_at=created,
                created_at=created,
            )
        )
    database.add_sensor(
        Sensor(id="sala-sensor", name="Sensore Sala", adapter_type="push", config={})
    )
    database.add_sensor(
        Sensor(id="camera-sensor", name="Sensore Camera", adapter_type="push", config={})
    )
    database.add_codec(
        Codec(
            id="codec",
            name="Midea",
            type="protocol",
            config={"protocol": "midea_follow_me"},
        )
    )
    rooms = (
        (SALA, "sala-device", "Condizionatore Sala", "sala-sensor", SALA_FOLLOW, "3"),
        (CAMERA, "camera-device", "Condizionatore Camera", "camera-sensor", CAMERA_FOLLOW, "auto"),
    )
    for remote_id, device_id, name, sensor_id, profile_id, fan in rooms:
        database.add_remote(
            Remote(
                id=remote_id,
                device_id=device_id,
                name=name,
                icon="climate",
                sort_order=0,
                sensor_id=sensor_id,
                fan_level=fan,
            )
        )
        for code_name, packet in (("power", _midea_frame(22)), ("off", _midea_frame(21))):
            database.add_code(
                Code(
                    id=f"{remote_id}-{code_name}",
                    remote_id=remote_id,
                    name=code_name,
                    frame_hex=frame_to_hex(packet),
                    pulses_us=tuple(decode_pulses(packet)),
                    label=None,
                    created_at=created,
                )
            )
        database.add_profile(
            FollowMeProfile(
                id=profile_id,
                name=f"Segui {name}",
                device_id=device_id,
                sensor_id=sensor_id,
                codec_id="codec",
                interval_seconds=180,
                stale_after_seconds=900,
                temp_min_c=-10,
                temp_max_c=50,
                activation_code_id=None,
                mode="dry_run",
                enabled=False,
                remote_id=remote_id,
            )
        )
    return database


def _midea_frame(temperature_c: int) -> bytes:
    nibble = {17: 0x0, 18: 0x1, 19: 0x3, 20: 0x2, 21: 0x6, 22: 0x7, 23: 0x5, 24: 0x4}
    middle = 0x3F | 0xC0
    tail = (nibble[temperature_c] << 4) | 0x0C
    values = (0xB2, (~0xB2) & 0xFF, middle, (~middle) & 0xFF, tail, (~tail) & 0xFF)
    bits = [(value >> shift) & 1 for value in values for shift in range(7, -1, -1)]
    pulses: list[int] = []
    for copy in range(2):
        pulses.extend((4500, 4500))
        for bit in bits:
            pulses.extend((560, 1710) if bit else (560, 595))
        pulses.extend((560, 5490) if copy == 0 else (560, 109460))
    return encode_pulses(pulses)
