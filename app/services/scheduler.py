from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import RoutineNotFound
from app.domain.records import (
    MissedPolicy,
    Routine,
    RoutineRun,
    RoutineStep,
    RoutineTrigger,
    RunOutcome,
    StepType,
)

ON_TIME = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class TriggerDraft:
    weekdays: tuple[int, ...]
    hour: int
    minute: int


@dataclass(frozen=True, slots=True)
class StepDraft:
    type: StepType
    params: Mapping[str, object]


class ProfileFollowMe:
    """Turns a saved profile on or off. The Follow Me engine comes later."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def enable(self, profile_id: str) -> None:
        self._set(profile_id, True)

    def disable(self, profile_id: str) -> None:
        self._set(profile_id, False)

    def _set(self, profile_id: str, enabled: bool) -> None:
        profile = self._database.get_profile(profile_id)
        if profile is None:
            raise RuntimeError(f"Unknown Follow Me profile {profile_id}")
        if profile.enabled == enabled:
            return
        self._database.update_profile_enabled(profile.id, enabled)


class Scheduler:
    """Runs due routines. One routine's failure does not stop the others."""

    def __init__(
        self,
        *,
        database: Database,
        send: Callable[[str], None],
        enable: Callable[[str], None],
        disable: Callable[[str], None],
        wait: Callable[[int], None],
        clock: Clock,
    ) -> None:
        self._database = database
        self._send = send
        self._enable = enable
        self._disable = disable
        self._wait = wait
        self._clock = clock

    def add_routine(
        self,
        *,
        name: str,
        timezone: str,
        missed_policy: MissedPolicy,
        recover_within_minutes: int | None,
        enabled: bool,
        triggers: Sequence[TriggerDraft],
        steps: Sequence[StepDraft],
    ) -> Routine:
        now = self._clock.now()
        routine = Routine(
            id=uuid4().hex,
            name=name,
            enabled=enabled,
            timezone=timezone,
            missed_policy=missed_policy,
            recover_within_minutes=recover_within_minutes,
            created_at=now,
        )
        self._database.add_routine(routine)
        for trigger in triggers:
            self._database.add_trigger(
                RoutineTrigger(
                    id=uuid4().hex,
                    routine_id=routine.id,
                    type="time",
                    weekdays=tuple(trigger.weekdays),
                    hour=trigger.hour,
                    minute=trigger.minute,
                )
            )
        for position, step in enumerate(steps):
            self._database.add_step(
                RoutineStep(
                    id=uuid4().hex,
                    routine_id=routine.id,
                    position=position,
                    type=step.type,
                    params=dict(step.params),
                )
            )
        return routine

    def list_routines(self) -> list[Routine]:
        return self._database.list_routines()

    def triggers(self, routine_id: str) -> list[RoutineTrigger]:
        self._require(routine_id)
        return self._database.list_triggers(routine_id)

    def steps(self, routine_id: str) -> list[RoutineStep]:
        self._require(routine_id)
        return self._database.list_steps(routine_id)

    def runs(self, routine_id: str) -> list[RoutineRun]:
        self._require(routine_id)
        return self._database.list_runs(routine_id)

    def delete_routine(self, routine_id: str) -> None:
        self._require(routine_id)
        self._database.delete_routine(routine_id)

    def tick(self, now: datetime | None = None) -> list[RoutineRun]:
        moment = self._clock.now() if now is None else now
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        finished: list[RoutineRun] = []
        for routine in self._database.list_routines():
            if not routine.enabled:
                continue
            try:
                finished.extend(self._tick_routine(routine, moment))
            except Exception as exc:
                finished.append(self._save_run(routine, "failed", str(exc), moment))
        return finished

    def _tick_routine(self, routine: Routine, now: datetime) -> list[RoutineRun]:
        zone = ZoneInfo(routine.timezone)
        local = now.astimezone(zone)
        finished: list[RoutineRun] = []
        for trigger in self._database.list_triggers(routine.id):
            decision = self._decision(routine, trigger, local, zone)
            if decision == "wait":
                continue
            if decision == "skip":
                self._database.put_slot(routine.id, trigger.id, local.date().isoformat(), "skipped")
                finished.append(self._save_run(routine, "skipped", None, now))
                continue
            finished.append(self._execute(routine, trigger, local, now))
        return finished

    def _decision(
        self,
        routine: Routine,
        trigger: RoutineTrigger,
        local: datetime,
        zone: ZoneInfo,
    ) -> str:
        if local.weekday() not in trigger.weekdays:
            return "wait"
        if self._database.get_slot(routine.id, trigger.id, local.date().isoformat()) is not None:
            return "wait"
        scheduled, exists = _scheduled(local.date(), trigger.hour, trigger.minute, zone)
        # Same tzinfo ignores fold, so the repeated hour must be compared in UTC.
        if _utc(local) < _utc(scheduled):
            return "wait"
        if not exists:
            return "skip"
        delay = _utc(local) - _utc(scheduled)
        if delay <= ON_TIME:
            return "run"
        window = routine.recover_within_minutes
        if (
            routine.missed_policy == "recover"
            and window is not None
            and delay <= timedelta(minutes=window)
        ):
            return "run"
        return "skip"

    def _execute(
        self,
        routine: Routine,
        trigger: RoutineTrigger,
        local: datetime,
        now: datetime,
    ) -> RoutineRun:
        enabled_now: list[str] = []
        outcome: RunOutcome = "success"
        detail: str | None = None
        try:
            for step in self._database.list_steps(routine.id):
                self._run_step(step, enabled_now)
        except Exception as exc:
            for profile_id in enabled_now:
                try:
                    self._disable(profile_id)
                except Exception:
                    continue
            outcome = "failed"
            detail = str(exc)
        self._database.put_slot(routine.id, trigger.id, local.date().isoformat(), outcome)
        return self._save_run(routine, outcome, detail, now)

    def _run_step(self, step: RoutineStep, enabled_now: list[str]) -> None:
        if step.type == "send_code":
            self._send(str(step.params["code_id"]))
            return
        if step.type == "wait":
            self._wait(int(str(step.params["seconds"])))
            return
        profile_id = str(step.params["profile_id"])
        if step.type == "follow_me_enable":
            self._enable(profile_id)
            enabled_now.append(profile_id)
            return
        self._disable(profile_id)
        if profile_id in enabled_now:
            enabled_now.remove(profile_id)

    def _save_run(
        self,
        routine: Routine,
        outcome: RunOutcome,
        detail: str | None,
        now: datetime,
    ) -> RoutineRun:
        run = RoutineRun(
            id=uuid4().hex,
            routine_id=routine.id,
            started_at=now,
            outcome=outcome,
            error_detail=detail,
        )
        self._database.add_run(run)
        return run

    def _require(self, routine_id: str) -> Routine:
        for routine in self._database.list_routines():
            if routine.id == routine_id:
                return routine
        raise RoutineNotFound()


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _scheduled(
    day: date,
    hour: int,
    minute: int,
    zone: ZoneInfo,
) -> tuple[datetime, bool]:
    naive = datetime(day.year, day.month, day.day, hour, minute)
    aware = naive.replace(tzinfo=zone)
    normalized = aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    return aware, normalized == naive
