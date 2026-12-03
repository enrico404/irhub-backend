from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import RoutineNotFound, ValidationError
from app.domain.records import Code, Codec, Device, FollowMeProfile, Remote, Sensor
from app.domain.settings import settings_from_mapping
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex
from app.main import create_app
from app.services.scheduler import ProfileFollowMe, Scheduler, StepDraft, TriggerDraft

ROME = ZoneInfo("Europe/Rome")
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


class FrozenClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


class Log:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.named: list[tuple[str, str]] = []
        self.temperatures: list[tuple[str, int]] = []
        self.enabled: list[str] = []
        self.disabled: list[str] = []
        self.activated: list[str] = []
        self.waited: list[int] = []
        self.fail_disable = False

    def send(self, code_id: str) -> None:
        if code_id == "boom":
            raise RuntimeError("device offline")
        self.sent.append(code_id)

    def send_named(self, remote_id: str, name: str) -> None:
        if name == "boom":
            raise RuntimeError("device offline")
        self.named.append((remote_id, name))

    def send_temperature(self, remote_id: str, temperature_c: int) -> None:
        self.temperatures.append((remote_id, temperature_c))

    def activate(self, profile_id: str) -> None:
        self.activated.append(profile_id)

    def enable(self, profile_id: str) -> None:
        self.enabled.append(profile_id)

    def disable(self, profile_id: str) -> None:
        self.disabled.append(profile_id)
        if self.fail_disable:
            raise RuntimeError("cannot disable")

    def wait(self, seconds: int) -> None:
        self.waited.append(seconds)


def _scheduler(clock: Clock | None = None) -> tuple[Database, Log, Scheduler]:
    database = Database(":memory:")
    log = Log()
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=clock if clock is not None else FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        activate=log.activate,
    )
    return database, log, scheduler


def _rome(
    year: int, month: int, day: int, hour: int, minute: int, second: int = 0, fold: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=ROME, fold=fold)


def test_weekday_example_heats_at_noon_and_turns_off_at_night() -> None:
    noon = _rome(2026, 12, 2, 12, 0)
    clock = FrozenClock(noon)
    database, log, scheduler = _scheduler(clock)
    scheduler.add_routine(
        name="Mezzogiorno",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=12,
                minute=0,
                steps=[
                    StepDraft(type="send_code", params={"code_id": "heat"}),
                    StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
                ],
            )
        ],
    )
    scheduler.add_routine(
        name="Sera",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=21,
                minute=30,
                steps=[
                    StepDraft(type="follow_me_disable", params={"profile_id": "feel"}),
                    StepDraft(type="send_code", params={"code_id": "off"}),
                ],
            )
        ],
    )

    assert [item.outcome for item in scheduler.tick()] == ["success"]
    assert log.sent == ["heat"]
    assert log.enabled == ["feel"]

    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 21, 30))] == ["success"]
    assert log.disabled == ["feel"]
    assert log.sent == ["heat", "off"]

    assert scheduler.tick(_rome(2026, 12, 5, 12, 0)) == []
    assert scheduler.tick() == []
    database.close()


def test_a_late_tick_still_runs_a_routine_inside_the_window() -> None:
    """A slow ping or sensor poll delays the tick; the command must still go out."""
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 4, 30))] == ["success"]
    assert log.sent == ["heat"]
    database.close()


def test_a_routine_missed_beyond_the_window_is_skipped_once() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 6))] == ["skipped"]
    assert scheduler.tick(_rome(2026, 12, 2, 12, 7)) == []
    assert log.sent == []
    database.close()


def test_a_quiet_day_does_not_fill_the_history_with_stale_misses() -> None:
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Martedì",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(1,),
                hour=7,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    # Checked on Thursday: Tuesday morning is much older than the horizon.
    scheduler.tick(_rome(2026, 12, 3, 9, 0))
    assert scheduler.runs(routine.id) == []
    database.close()


def test_recovery_reaches_back_across_midnight() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Tardi",
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=20,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=23,
                minute=50,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    # Wednesday 00:05 is fifteen minutes after Tuesday 23:50.
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 3, 0, 5))] == ["success"]
    assert log.sent == ["heat"]
    database.close()


def test_two_routines_with_the_same_name_keep_separate_slots() -> None:
    database, log, scheduler = _scheduler()
    for _ in range(2):
        scheduler.add_routine(
            name="Mattina",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=(2,),
                    hour=12,
                    minute=0,
                    steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
                )
            ],
        )

    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 0))] == [
        "success",
        "success",
    ]
    assert log.sent == ["heat", "heat"]
    database.close()


def test_the_next_run_is_the_closest_trigger_still_ahead() -> None:
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Mattina e sera",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=7,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            ),
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=19,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            ),
        ],
    )

    # Wednesday 08:00: the morning slot has passed, the evening one is next.
    assert scheduler.next_run(routine, now=_rome(2026, 12, 2, 8, 0)) == NOW.replace(
        hour=18, minute=0, second=0
    )
    # Friday 20:00: the next one is Monday morning.
    monday = scheduler.next_run(routine, now=_rome(2026, 12, 4, 20, 0))
    assert monday is not None
    assert monday.astimezone(ROME) == _rome(2026, 12, 7, 7, 0)
    database.close()


def test_a_disabled_routine_has_no_next_run() -> None:
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Spenta",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=False,
        triggers=[
            TriggerDraft(
                weekdays=(0,),
                hour=7,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    assert scheduler.next_run(routine, now=_rome(2026, 12, 2, 8, 0)) is None
    database.close()


def test_a_routine_can_be_rewritten_without_losing_its_history() -> None:
    database, log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Mattina",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    scheduler.tick(_rome(2026, 12, 2, 12, 0))

    updated = scheduler.update_routine(
        routine.id,
        name="Pomeriggio",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=15,
                minute=30,
                steps=[StepDraft(type="send_code", params={"code_id": "off"})],
            )
        ],
    )

    assert updated.id == routine.id
    assert updated.name == "Pomeriggio"
    assert [(item.hour, item.minute) for item in scheduler.triggers(routine.id)] == [(15, 30)]
    assert len(scheduler.runs(routine.id)) == 1
    # The new time is a fresh slot, so it fires on the same day.
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 15, 30))] == ["success"]
    assert log.sent == ["heat", "off"]
    database.close()


def test_editing_a_routine_does_not_repeat_the_run_of_the_same_time() -> None:
    """Found in the browser: editing at 12:22 re-ran the 12:18 occurrence."""
    database, log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=18,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    scheduler.tick(_rome(2026, 12, 2, 12, 18))
    assert log.sent == ["heat"]

    # The person only changes the name and the wait, keeping the same time.
    scheduler.update_routine(
        routine.id,
        name="Pranzo nuovo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=18,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    scheduler.tick(_rome(2026, 12, 2, 12, 22))

    assert log.sent == ["heat"]
    assert len(scheduler.runs(routine.id)) == 1
    database.close()


def test_a_changed_time_is_a_new_occurrence_worth_running() -> None:
    database, log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=18,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    scheduler.tick(_rome(2026, 12, 2, 12, 18))
    assert log.sent == ["heat"]

    scheduler.update_routine(
        routine.id,
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=20,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    scheduler.tick(_rome(2026, 12, 2, 12, 21))

    assert log.sent == ["heat", "heat"]
    database.close()


def test_the_next_run_never_points_at_an_occurrence_already_done() -> None:
    """Found in the browser: after an edit the badge said "today 12:18" at 12:22."""
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Pranzo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2, 3, 4),
                hour=12,
                minute=18,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    before = scheduler.next_run(routine, now=_rome(2026, 12, 2, 12, 10))
    assert before is not None
    assert before.astimezone(ROME) == _rome(2026, 12, 2, 12, 18)

    scheduler.tick(_rome(2026, 12, 2, 12, 18))

    after = scheduler.next_run(routine, now=_rome(2026, 12, 2, 12, 22))
    assert after is not None
    assert after.astimezone(ROME) == _rome(2026, 12, 3, 12, 18)
    database.close()


def test_the_history_keeps_the_three_newest_runs() -> None:
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Ogni giorno",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    for day in (30, 1, 2):
        scheduler.tick(datetime(2026, 11 if day == 30 else 12, day, 11, 0, tzinfo=UTC))

    detail = scheduler.detail(routine, now=_rome(2026, 12, 2, 13, 0))

    assert len(detail.recent_runs) == 3
    assert detail.next_run_at is not None
    database.close()


def test_dst_skips_the_missing_hour_and_fires_the_repeated_hour_once() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Notte",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(6,),
                hour=2,
                minute=30,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )

    assert scheduler.tick(_rome(2026, 3, 29, 1, 30)) == []
    skipped = scheduler.tick(_rome(2026, 3, 29, 3, 30))
    assert [item.outcome for item in skipped] == ["skipped"]
    assert log.sent == []

    database.close()
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Notte",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(6,),
                hour=2,
                minute=30,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 10, 25, 2, 30, fold=0))] == [
        "success"
    ]
    assert scheduler.tick(_rome(2026, 10, 25, 2, 30, fold=1)) == []
    assert log.sent == ["heat"]

    database.close()
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Notte",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(6,),
                hour=2,
                minute=30,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 10, 25, 2, 30, fold=1))] == [
        "skipped"
    ]
    assert log.sent == []
    database.close()


def test_missed_run_is_skipped_or_recovered_within_the_window() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Recupero",
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=15,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[
                    StepDraft(type="wait", params={"seconds": 2}),
                    StepDraft(type="send_code", params={"code_id": "heat"}),
                ],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 0, 45))] == ["success"]
    assert log.waited == [2]
    assert log.sent == ["heat"]

    database.close()
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Recupero",
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=15,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 10))] == ["success"]
    assert log.sent == ["heat"]

    database.close()
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Tardi",
        timezone="Europe/Rome",
        missed_policy="recover",
        recover_within_minutes=15,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 20))] == ["skipped"]
    assert log.sent == []

    database.close()
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Puntuale",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    disabled = scheduler.add_routine(
        name="Spenta",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=False,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
            )
        ],
    )
    assert [item.outcome for item in scheduler.tick(_rome(2026, 12, 2, 12, 10))] == ["skipped"]
    assert log.sent == []
    assert scheduler.runs(disabled.id) == []
    database.close()


def test_a_failed_routine_reverts_follow_me_and_does_not_block_the_next() -> None:
    database, log, scheduler = _scheduler()
    log.fail_disable = True
    scheduler.add_routine(
        name="Allarme",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[
                    StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
                    StepDraft(type="send_code", params={"code_id": "boom"}),
                ],
            )
        ],
    )
    scheduler.add_routine(
        name="Dopo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[StepDraft(type="send_code", params={"code_id": "ok"})],
            )
        ],
    )

    runs = scheduler.tick(datetime(2026, 12, 2, 11, 0))

    assert [(item.outcome, item.error_detail) for item in scheduler.runs(runs[0].routine_id)] == [
        ("failed", "device offline")
    ]
    assert log.enabled == ["feel"]
    assert log.disabled == ["feel"]
    assert log.sent == ["ok"]
    with pytest.raises(RoutineNotFound):
        scheduler.delete_routine("missing")
    scheduler.delete_routine(runs[1].routine_id)
    assert [item.name for item in scheduler.list_routines()] == ["Allarme"]
    database.close()


def test_a_profile_disabled_by_the_routine_is_not_enabled_again_on_failure() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Netto",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(2,),
                hour=12,
                minute=0,
                steps=[
                    StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
                    StepDraft(type="follow_me_disable", params={"profile_id": "feel"}),
                    StepDraft(type="send_code", params={"code_id": "boom"}),
                ],
            )
        ],
    )

    runs = scheduler.tick(_rome(2026, 12, 2, 12, 0))

    assert runs[0].outcome == "failed"
    assert log.disabled == ["feel"]
    database.close()


def test_profile_switch_stores_the_enabled_flag() -> None:
    database = Database(":memory:")
    database.add_device(
        Device(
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
    )
    database.add_sensor(Sensor(id="sen-1", name="Stanza", adapter_type="push", config={}))
    database.add_codec(Codec(id="cod-1", name="Tabella", type="lookup_table", config={}))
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
            enabled=False,
        )
    )
    switch = ProfileFollowMe(database)

    switch.enable("pro-1")
    switch.enable("pro-1")
    stored = database.get_profile("pro-1")
    assert stored is not None
    assert stored.enabled is True
    switch.disable("pro-1")
    stored = database.get_profile("pro-1")
    assert stored is not None
    assert stored.enabled is False
    with pytest.raises(RuntimeError):
        switch.enable("missing")
    database.close()


def test_two_times_in_one_routine_send_the_same_actions_twice() -> None:
    database = Database(":memory:")
    log = Log()
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        activate=log.activate,
    )
    device_id, remote_id, profile_id = _climate_world(database)

    scheduler.add_routine(
        name="Mattina e sera",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=7,
                minute=0,
                steps=[
                    StepDraft(
                        type="climate_temp", params={"remote_id": remote_id, "temperature_c": 22}
                    ),
                    StepDraft(type="follow_me_enable", params={"profile_id": profile_id}),
                    StepDraft(
                        type="send_code_name", params={"remote_id": remote_id, "name": "power"}
                    ),
                ],
            ),
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=19,
                minute=0,
                steps=[
                    StepDraft(
                        type="climate_temp", params={"remote_id": remote_id, "temperature_c": 22}
                    ),
                    StepDraft(type="follow_me_enable", params={"profile_id": profile_id}),
                    StepDraft(
                        type="send_code_name", params={"remote_id": remote_id, "name": "power"}
                    ),
                ],
            ),
        ],
    )

    assert scheduler.tick(_rome(2026, 12, 2, 7, 0)) != []
    assert scheduler.tick(_rome(2026, 12, 2, 19, 0)) != []
    assert scheduler.tick(_rome(2026, 12, 2, 19, 1)) == []

    assert log.temperatures == [(remote_id, 22), (remote_id, 22)]
    assert log.enabled == [profile_id, profile_id]
    assert log.activated == [profile_id, profile_id]
    assert log.named == [(remote_id, "power"), (remote_id, "power")]
    assert device_id
    database.close()


def test_a_relative_degree_step_goes_through_the_scheduler() -> None:
    """A routine saying "one degree up" must reach the service that reads the target."""
    database = Database(":memory:")
    log = Log()
    stepped: list[tuple[str, int]] = []
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        step_temperature=lambda remote_id, delta: stepped.append((remote_id, delta)),
        activate=log.activate,
    )
    _device_id, remote_id, _profile_id = _climate_world(database)
    # Triggers are stored in the routine's local time, and NOW is UTC: 08:00Z is 09:00 Rome.
    local = NOW.astimezone(ROME)
    scheduler.add_routine(
        name="Un grado",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(local.weekday(),),
                hour=local.hour,
                minute=local.minute,
                steps=[
                    StepDraft(
                        type="climate_step",
                        params={"remote_id": remote_id, "delta_c": 1},
                    )
                ],
            )
        ],
    )

    scheduler.tick(NOW)

    assert stepped == [(remote_id, 1)]
    database.close()


def test_a_relative_degree_step_refuses_a_remote_without_a_midea_command() -> None:
    database = Database(":memory:")
    log = Log()
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        activate=log.activate,
    )
    _device_id, remote_id, _profile_id = _climate_world(database, midea=False)

    with pytest.raises(ValidationError):
        scheduler.add_routine(
            name="Un grado",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=(0,),
                    hour=7,
                    minute=0,
                    steps=[
                        StepDraft(
                            type="climate_step",
                            params={"remote_id": remote_id, "delta_c": -1},
                        )
                    ],
                )
            ],
        )
    database.close()


def test_a_start_and_an_end_time_send_their_own_commands() -> None:
    """The whole point of the change: 07:00 heats, 19:00 turns the air off."""
    database = Database(":memory:")
    log = Log()
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        activate=log.activate,
    )
    _device_id, remote_id, profile_id = _climate_world(database)

    scheduler.add_routine(
        name="Giornata",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=7,
                minute=0,
                steps=[
                    StepDraft(
                        type="climate_temp", params={"remote_id": remote_id, "temperature_c": 24}
                    ),
                    StepDraft(type="follow_me_enable", params={"profile_id": profile_id}),
                ],
            ),
            TriggerDraft(
                weekdays=(0, 1, 2, 3, 4),
                hour=19,
                minute=0,
                steps=[
                    StepDraft(type="follow_me_disable", params={"profile_id": profile_id}),
                    StepDraft(
                        type="send_code_name", params={"remote_id": remote_id, "name": "power"}
                    ),
                ],
            ),
        ],
    )

    scheduler.tick(_rome(2026, 12, 2, 7, 0))
    assert log.temperatures == [(remote_id, 24)]
    assert log.enabled == [profile_id]
    assert log.activated == [profile_id]

    scheduler.tick(_rome(2026, 12, 2, 19, 0))
    assert log.temperatures == [(remote_id, 24)]
    assert log.disabled == [profile_id]
    assert log.named == [(remote_id, "power")]
    database.close()


def test_a_routine_refuses_a_button_or_a_frame_it_cannot_use() -> None:
    database = Database(":memory:")
    log = Log()
    scheduler = Scheduler(
        database=database,
        send=log.send,
        enable=log.enable,
        disable=log.disable,
        wait=log.wait,
        clock=FrozenClock(NOW),
        send_named=log.send_named,
        send_temperature=log.send_temperature,
        activate=log.activate,
    )
    _device_id, remote_id, _profile_id = _climate_world(database, midea=False)

    with pytest.raises(ValidationError):
        scheduler.add_routine(
            name="Tasto che non c'e'",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=(0,),
                    hour=7,
                    minute=0,
                    steps=[
                        StepDraft(
                            type="send_code_name",
                            params={"remote_id": remote_id, "name": "missing"},
                        )
                    ],
                )
            ],
        )
    with pytest.raises(ValidationError):
        scheduler.add_routine(
            name="Clima senza gradi",
            timezone="Europe/Rome",
            missed_policy="skip",
            recover_within_minutes=None,
            enabled=True,
            triggers=[
                TriggerDraft(
                    weekdays=(0,),
                    hour=7,
                    minute=0,
                    steps=[
                        StepDraft(
                            type="climate_temp",
                            params={"remote_id": remote_id, "temperature_c": 22},
                        )
                    ],
                )
            ],
        )
    assert scheduler.list_routines() == []
    database.close()


def test_the_enabled_switch_is_saved() -> None:
    database, _log, scheduler = _scheduler()
    routine = scheduler.add_routine(
        name="Mattina",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[
            TriggerDraft(
                weekdays=(0,),
                hour=7,
                minute=0,
                steps=[StepDraft(type="wait", params={"seconds": 1})],
            )
        ],
    )

    updated = scheduler.set_enabled(routine.id, False)

    assert updated.enabled is False
    assert scheduler.list_routines()[0].enabled is False
    database.close()


def _climate_world(database: Database, *, midea: bool = True) -> tuple[str, str, str]:
    """A device with a climate remote, a learned button, and one Follow Me profile."""
    device = Device(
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
    database.add_device(device)
    database.add_remote(
        Remote(
            id="rem-1",
            device_id=device.id,
            name="Clima",
            icon="climate",
            sort_order=0,
        )
    )
    packet = encode_pulses([560, 1690])
    if midea:
        packet = _midea_frame(22)
    database.add_code(
        Code(
            id="code-1",
            remote_id="rem-1",
            name="power",
            frame_hex=frame_to_hex(packet),
            pulses_us=tuple(decode_pulses(packet)),
            label=None,
            created_at=NOW,
        )
    )
    database.add_sensor(Sensor(id="sen-1", name="Stanza", adapter_type="push", config={}))
    database.add_codec(Codec(id="cod-1", name="Tabella", type="lookup_table", config={}))
    database.add_profile(
        FollowMeProfile(
            id="pro-1",
            name="Segui",
            device_id=device.id,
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
    )
    return device.id, "rem-1", "pro-1"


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


@pytest.fixture
async def api_client():
    database = Database(":memory:")
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret"}),
        database=database,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        yield client
    database.close()


@pytest.mark.asyncio
async def test_routines_can_be_saved_over_http(api_client: httpx.AsyncClient) -> None:
    denied = await api_client.get("/api/routines", headers={"Authorization": "Bearer no"})
    assert denied.status_code == 401

    created = await api_client.post(
        "/api/routines",
        json={
            "name": "Mezzogiorno",
            "timezone": "Europe/Rome",
            "missed_policy": "skip",
            "triggers": [
                {
                    "weekdays": [0, 1, 2, 3, 4],
                    "hour": 12,
                    "minute": 0,
                    "steps": [{"type": "send_code", "params": {"code_id": "heat"}}],
                }
            ],
        },
    )
    assert created.status_code == 201
    body = created.json()
    routine_id = body["id"]
    assert body["next_run_at"] is not None
    assert body["recent_runs"] == []

    listed = await api_client.get("/api/routines")
    assert listed.json()[0]["name"] == "Mezzogiorno"
    assert listed.json()[0]["next_run_at"] is not None
    triggers = await api_client.get(f"/api/routines/{routine_id}/triggers")
    assert triggers.json()[0]["weekdays"] == [0, 1, 2, 3, 4]
    assert triggers.json()[0]["steps"][0]["params"] == {"code_id": "heat"}
    steps = await api_client.get(f"/api/routines/{routine_id}/steps")
    assert steps.json()[0]["params"] == {"code_id": "heat"}
    assert (await api_client.delete(f"/api/routines/{routine_id}")).status_code == 204


@pytest.mark.asyncio
async def test_a_routine_can_be_rewritten_over_http(api_client: httpx.AsyncClient) -> None:
    created = await api_client.post(
        "/api/routines",
        json={
            "name": "Mattina",
            "timezone": "Europe/Rome",
            "missed_policy": "skip",
            "triggers": [
                {
                    "weekdays": [0],
                    "hour": 7,
                    "minute": 0,
                    "steps": [{"type": "wait", "params": {"seconds": 1}}],
                }
            ],
        },
    )
    routine_id = created.json()["id"]
    patched = await api_client.patch(f"/api/routines/{routine_id}", json={"enabled": False})
    assert patched.json()["enabled"] is False

    replaced = await api_client.put(
        f"/api/routines/{routine_id}",
        json={
            "name": "Sera",
            "timezone": "Europe/Rome",
            "missed_policy": "recover",
            "recover_within_minutes": 15,
            "triggers": [
                {
                    "weekdays": [4, 5],
                    "hour": 21,
                    "minute": 30,
                    "steps": [
                        {"type": "wait", "params": {"seconds": 2}},
                        {"type": "wait", "params": {"seconds": 3}},
                    ],
                },
                {
                    "weekdays": [4, 5],
                    "hour": 8,
                    "minute": 0,
                    "steps": [{"type": "wait", "params": {"seconds": 4}}],
                },
            ],
        },
    )

    assert replaced.status_code == 200
    body = replaced.json()
    assert body["id"] == routine_id
    assert body["name"] == "Sera"
    # Rewriting keeps the switch where the person left it.
    assert body["enabled"] is False
    assert [item["hour"] for item in body["triggers"]] == [8, 21]
    # Each time keeps its own actions, in the order they were written.
    assert [item["params"]["seconds"] for item in body["triggers"][1]["steps"]] == [2, 3]
    assert [item["params"]["seconds"] for item in body["triggers"][0]["steps"]] == [4]
    assert body["next_run_at"] is None

    missing = await api_client.put(
        "/api/routines/missing",
        json={
            "name": "Nessuna",
            "triggers": [
                {
                    "weekdays": [0],
                    "hour": 7,
                    "minute": 0,
                    "steps": [{"type": "wait", "params": {"seconds": 1}}],
                }
            ],
        },
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_a_routine_without_times_or_actions_is_refused(
    api_client: httpx.AsyncClient,
) -> None:
    no_triggers = await api_client.post(
        "/api/routines",
        json={"name": "Vuota", "triggers": []},
    )
    assert no_triggers.status_code == 422
    assert no_triggers.json()["translation_key"] == "errors.routine.triggers"

    no_steps = await api_client.post(
        "/api/routines",
        json={
            "name": "Senza azioni",
            "triggers": [{"weekdays": [0], "hour": 7, "minute": 0, "steps": []}],
        },
    )
    assert no_steps.status_code == 422
    assert no_steps.json()["translation_key"] == "errors.routine.time_steps"

    # A time left without actions is the mistake this screen used to allow.
    one_empty = await api_client.post(
        "/api/routines",
        json={
            "name": "Fine senza comando",
            "triggers": [
                {
                    "weekdays": [0],
                    "hour": 7,
                    "minute": 0,
                    "steps": [{"type": "wait", "params": {"seconds": 1}}],
                },
                {"weekdays": [0], "hour": 19, "minute": 0, "steps": []},
            ],
        },
    )
    assert one_empty.status_code == 422
    assert one_empty.json()["translation_key"] == "errors.routine.time_steps"


@pytest.mark.asyncio
async def test_a_routine_keeps_two_times_and_three_actions(
    api_client: httpx.AsyncClient,
) -> None:
    created = await api_client.post(
        "/api/routines",
        json={
            "name": "Mattina e sera",
            "timezone": "Europe/Rome",
            "missed_policy": "skip",
            "triggers": [
                {
                    "weekdays": [0, 1, 2, 3, 4],
                    "hour": 7,
                    "minute": 0,
                    "steps": [
                        {"type": "wait", "params": {"seconds": 1}},
                        {"type": "wait", "params": {"seconds": 2}},
                        {"type": "wait", "params": {"seconds": 3}},
                    ],
                },
                {
                    "weekdays": [0, 1, 2, 3, 4],
                    "hour": 19,
                    "minute": 0,
                    "steps": [{"type": "wait", "params": {"seconds": 30}}],
                },
            ],
        },
    )

    assert created.status_code == 201
    body = created.json()
    assert sorted(item["hour"] for item in body["triggers"]) == [7, 19]
    assert [item["params"]["seconds"] for item in body["triggers"][0]["steps"]] == [1, 2, 3]
    assert [item["params"]["seconds"] for item in body["triggers"][1]["steps"]] == [30]

    listed = (await api_client.get("/api/routines")).json()
    assert listed[0]["triggers"][1]["minute"] == 0
    assert len(listed[0]["triggers"][0]["steps"]) == 3

    off = await api_client.patch(f"/api/routines/{body['id']}", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False
