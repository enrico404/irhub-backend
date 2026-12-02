from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import RoutineNotFound
from app.domain.records import Codec, Device, FollowMeProfile, Sensor
from app.domain.settings import settings_from_mapping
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
        self.enabled: list[str] = []
        self.disabled: list[str] = []
        self.waited: list[int] = []
        self.fail_disable = False

    def send(self, code_id: str) -> None:
        if code_id == "boom":
            raise RuntimeError("device offline")
        self.sent.append(code_id)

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
        triggers=[TriggerDraft(weekdays=(0, 1, 2, 3, 4), hour=12, minute=0)],
        steps=[
            StepDraft(type="send_code", params={"code_id": "heat"}),
            StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
        ],
    )
    scheduler.add_routine(
        name="Sera",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[TriggerDraft(weekdays=(0, 1, 2, 3, 4), hour=21, minute=30)],
        steps=[
            StepDraft(type="follow_me_disable", params={"profile_id": "feel"}),
            StepDraft(type="send_code", params={"code_id": "off"}),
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


def test_dst_skips_the_missing_hour_and_fires_the_repeated_hour_once() -> None:
    database, log, scheduler = _scheduler()
    scheduler.add_routine(
        name="Notte",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[TriggerDraft(weekdays=(6,), hour=2, minute=30)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(6,), hour=2, minute=30)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(6,), hour=2, minute=30)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[
            StepDraft(type="wait", params={"seconds": 2}),
            StepDraft(type="send_code", params={"code_id": "heat"}),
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
    )
    disabled = scheduler.add_routine(
        name="Spenta",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=False,
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[StepDraft(type="send_code", params={"code_id": "heat"})],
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[
            StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
            StepDraft(type="send_code", params={"code_id": "boom"}),
        ],
    )
    scheduler.add_routine(
        name="Dopo",
        timezone="Europe/Rome",
        missed_policy="skip",
        recover_within_minutes=None,
        enabled=True,
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[StepDraft(type="send_code", params={"code_id": "ok"})],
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
        triggers=[TriggerDraft(weekdays=(2,), hour=12, minute=0)],
        steps=[
            StepDraft(type="follow_me_enable", params={"profile_id": "feel"}),
            StepDraft(type="follow_me_disable", params={"profile_id": "feel"}),
            StepDraft(type="send_code", params={"code_id": "boom"}),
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
            "triggers": [{"weekdays": [0, 1, 2, 3, 4], "hour": 12, "minute": 0}],
            "steps": [{"type": "send_code", "params": {"code_id": "heat"}}],
        },
    )
    assert created.status_code == 201
    routine_id = created.json()["id"]

    listed = await api_client.get("/api/routines")
    assert listed.json()[0]["name"] == "Mezzogiorno"
    triggers = await api_client.get(f"/api/routines/{routine_id}/triggers")
    assert triggers.json()[0]["weekdays"] == [0, 1, 2, 3, 4]
    steps = await api_client.get(f"/api/routines/{routine_id}/steps")
    assert steps.json()[0]["params"] == {"code_id": "heat"}
    assert (await api_client.delete(f"/api/routines/{routine_id}")).status_code == 204
