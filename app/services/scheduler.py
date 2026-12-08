import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import RoutineNotFound, ValidationError
from app.domain.records import (
    MissedPolicy,
    Remote,
    Routine,
    RoutineRun,
    RoutineStep,
    RoutineTrigger,
    RunOutcome,
    StepType,
)
from app.ir.frames import frame_from_hex
from app.runtime import EventHub
from app.services.codecs import is_midea_active_frame

# How late a tick may land and still count as on time. The monitor loop refreshes
# devices and polls sensors before running routines, so a slow hub can delay a tick
# by tens of seconds; a one-minute window dropped the 12:00 command entirely.
LATE_WINDOW = timedelta(minutes=5)

# A miss older than this is not written down: yesterday's 21:30 is not news at noon,
# and the history should only show misses a person might still wonder about.
MISSED_HORIZON = timedelta(hours=2)

# How far back the most recent occurrence is searched. Two days covers any weekday set
# exactly once, including a routine that was due minutes before midnight.
LOOKBACK_DAYS = 2

# How far ahead the next run is searched. One week plus a day covers every weekday set.
LOOKAHEAD_DAYS = 8


@dataclass(frozen=True, slots=True)
class StepDraft:
    type: StepType
    params: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class TriggerDraft:
    """A time and the actions it sends: the morning and the evening differ."""

    weekdays: tuple[int, ...]
    hour: int
    minute: int
    steps: Sequence[StepDraft] = ()


@dataclass(frozen=True, slots=True)
class RoutineDetail:
    """A routine with everything a screen needs, in one request."""

    routine: Routine
    triggers: list[RoutineTrigger]
    steps: list[RoutineStep]
    next_run_at: datetime | None
    recent_runs: list[RoutineRun]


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
        send_named: Callable[[str, str], None] | None = None,
        send_temperature: Callable[[str, int], None] | None = None,
        step_temperature: Callable[[str, int], object] | None = None,
        activate: Callable[[str], None] | None = None,
        events: EventHub | None = None,
    ) -> None:
        self._database = database
        self._send = send
        self._enable = enable
        self._disable = disable
        self._wait = wait
        self._clock = clock
        self._send_named = send_named
        self._send_temperature = send_temperature
        self._step_temperature = step_temperature
        self._activate = activate
        self._events = events
        # A tick sends infrared and only then records the slot. A save that rewrites
        # the times in the middle of that send used to drop the slot and fire again.
        self._gate = threading.Lock()

    def add_routine(
        self,
        *,
        name: str,
        timezone: str,
        missed_policy: MissedPolicy,
        recover_within_minutes: int | None,
        enabled: bool,
        triggers: Sequence[TriggerDraft],
    ) -> Routine:
        now = self._clock.now()
        self._validate(triggers)
        routine = Routine(
            id=uuid4().hex,
            name=name,
            enabled=enabled,
            timezone=timezone,
            missed_policy=missed_policy,
            recover_within_minutes=recover_within_minutes,
            created_at=now,
        )
        with self._gate, self._database.transaction():
            self._database.add_routine(routine)
            self._append_triggers(routine.id, triggers)
        return routine

    def update_routine(
        self,
        routine_id: str,
        *,
        name: str,
        timezone: str,
        missed_policy: MissedPolicy,
        recover_within_minutes: int | None,
        triggers: Sequence[TriggerDraft],
    ) -> Routine:
        """Rewrite a routine in place, keeping its id, enabled flag, and history."""
        self._validate(triggers)
        with self._gate:
            current = self._require(routine_id)
            updated = Routine(
                id=current.id,
                name=name,
                enabled=current.enabled,
                timezone=timezone,
                missed_policy=missed_policy,
                recover_within_minutes=recover_within_minutes,
                created_at=current.created_at,
            )
            with self._database.transaction():
                self._database.update_routine(updated)
                # Slots cascade away with the triggers: carry them over by time, not by id.
                carried = self._slots_by_trigger_time(current.id)
                self._database.delete_triggers(current.id)
                self._append_triggers(current.id, triggers)
                self._restore_slots(current.id, carried)
        return updated

    def _slots_by_trigger_time(self, routine_id: str) -> dict[tuple[int, int], dict[str, str]]:
        """Slots already decided, keyed by the clock time they belong to.

        The weekday set is not part of the key: widening Monday-Friday to include
        Saturday must not replay today's 08:00. Rewriting a routine used to
        renumber its triggers, so an edit at 12:22 made the 12:18 occurrence run
        a second time. The time is what identifies an occurrence, not the trigger id.
        Two triggers that share a clock time keep both of their slots.
        """
        kept: dict[tuple[int, int], dict[str, str]] = {}
        for trigger in self._database.list_triggers(routine_id):
            key = (trigger.hour, trigger.minute)
            kept.setdefault(key, {}).update(self._database.list_slots(trigger.id))
        return kept

    def _restore_slots(
        self,
        routine_id: str,
        carried: dict[tuple[int, int], dict[str, str]],
    ) -> None:
        for trigger in self._database.list_triggers(routine_id):
            key = (trigger.hour, trigger.minute)
            for local_date, outcome in carried.get(key, {}).items():
                if date.fromisoformat(local_date).weekday() not in trigger.weekdays:
                    continue
                self._database.put_slot(routine_id, trigger.id, local_date, outcome)

    def _append_triggers(self, routine_id: str, triggers: Sequence[TriggerDraft]) -> None:
        for trigger in triggers:
            trigger_id = uuid4().hex
            self._database.add_trigger(
                RoutineTrigger(
                    id=trigger_id,
                    routine_id=routine_id,
                    type="time",
                    weekdays=tuple(trigger.weekdays),
                    hour=trigger.hour,
                    minute=trigger.minute,
                )
            )
            self._append_steps(trigger_id, trigger.steps)

    def _append_steps(self, trigger_id: str, steps: Sequence[StepDraft]) -> None:
        for position, step in enumerate(steps):
            self._database.add_step(
                RoutineStep(
                    id=uuid4().hex,
                    trigger_id=trigger_id,
                    position=position,
                    type=step.type,
                    params=dict(step.params),
                )
            )

    def list_routines(self) -> list[Routine]:
        return self._database.list_routines()

    def detail(self, routine: Routine, *, now: datetime | None = None) -> RoutineDetail:
        triggers = self._database.list_triggers(routine.id)
        return RoutineDetail(
            routine=routine,
            triggers=triggers,
            steps=self._steps_by_trigger(triggers),
            next_run_at=self.next_run(routine, now=now),
            recent_runs=self._database.list_runs(routine.id)[:3],
        )

    def _steps_by_trigger(self, triggers: Sequence[RoutineTrigger]) -> list[RoutineStep]:
        """Every action of the routine, grouped by the time it belongs to."""
        found: list[RoutineStep] = []
        for trigger in triggers:
            found.extend(self._database.list_steps(trigger.id))
        return found

    def triggers(self, routine_id: str) -> list[RoutineTrigger]:
        self._require(routine_id)
        return self._database.list_triggers(routine_id)

    def routine(self, routine_id: str) -> Routine:
        """The saved routine, or `RoutineNotFound`."""
        return self._require(routine_id)

    def steps(self, routine_id: str) -> list[RoutineStep]:
        self._require(routine_id)
        return self._steps_by_trigger(self._database.list_triggers(routine_id))

    def runs(self, routine_id: str) -> list[RoutineRun]:
        self._require(routine_id)
        return self._database.list_runs(routine_id)

    def delete_routine(self, routine_id: str) -> None:
        with self._gate:
            self._require(routine_id)
            self._database.delete_routine(routine_id)

    def set_enabled(self, routine_id: str, enabled: bool) -> Routine:
        with self._gate:
            routine = self._require(routine_id)
            updated = Routine(
                id=routine.id,
                name=routine.name,
                enabled=enabled,
                timezone=routine.timezone,
                missed_policy=routine.missed_policy,
                recover_within_minutes=routine.recover_within_minutes,
                created_at=routine.created_at,
            )
            self._database.update_routine(updated)
            return updated

    def next_run(self, routine: Routine, *, now: datetime | None = None) -> datetime | None:
        """The next moment this routine will fire, in UTC, or None if it is off."""
        if not routine.enabled:
            return None
        moment = now if now is not None else self._clock.now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        zone = ZoneInfo(routine.timezone)
        local = moment.astimezone(zone)
        earliest: datetime | None = None
        for trigger in self._database.list_triggers(routine.id):
            found = self._next_for_trigger(routine, trigger, local, zone)
            if found is not None and (earliest is None or found < earliest):
                earliest = found
        return earliest

    def _next_for_trigger(
        self,
        routine: Routine,
        trigger: RoutineTrigger,
        local: datetime,
        zone: ZoneInfo,
    ) -> datetime | None:
        window = self._window(routine)
        for offset in range(LOOKAHEAD_DAYS):
            day = local.date() + timedelta(days=offset)
            if day.weekday() not in trigger.weekdays:
                continue
            scheduled, exists = _scheduled(day, trigger.hour, trigger.minute, zone)
            if not exists:
                continue
            if self._database.get_slot(routine.id, trigger.id, day.isoformat()) is not None:
                # This occurrence is already decided: the next one is later.
                continue
            if _utc(local) - _utc(scheduled) <= window:
                # Future, or still pending: it fires at the next tick.
                return _utc(scheduled)
        return None

    def _window(self, routine: Routine) -> timedelta:
        """How long after its time a routine may still fire."""
        late = LATE_WINDOW
        if routine.missed_policy == "recover" and routine.recover_within_minutes is not None:
            return max(late, timedelta(minutes=routine.recover_within_minutes))
        return late

    def _validate(self, triggers: Sequence[TriggerDraft]) -> None:
        """Refuse a routine that cannot work, so the screen says why instead of failing at 7."""
        if not triggers:
            raise ValidationError(
                "errors.routine.triggers",
                "A routine needs at least one time",
            )
        checked_remotes: set[str] = set()
        checked_buttons: set[tuple[str, str]] = set()
        for trigger in triggers:
            self._prove_trigger(trigger)
            if not trigger.steps:
                raise ValidationError(
                    "errors.routine.time_steps",
                    "Every time needs at least one action",
                )
            commanded: list[str] = []
            follows: list[str] = []
            for step in trigger.steps:
                if step.type == "send_code":
                    code = self._database.get_code(str(step.params["code_id"]))
                    if code is not None:
                        commanded.append(code.remote_id)
                if step.type in {"send_code_name", "climate_temp", "climate_step"}:
                    commanded.append(str(step.params["remote_id"]))
                if step.type in {"follow_me_enable", "follow_me_disable"}:
                    follows.append(str(step.params["profile_id"]))
                if step.type == "send_code_name":
                    remote_id = str(step.params["remote_id"])
                    name = str(step.params["name"])
                    if (remote_id, name) in checked_buttons:
                        continue
                    checked_buttons.add((remote_id, name))
                    self._require_remote(remote_id)
                    self._require_button(remote_id, name)
                    continue
                if step.type == "climate_step":
                    remote_id = str(step.params["remote_id"])
                    if remote_id in checked_remotes:
                        continue
                    checked_remotes.add(remote_id)
                    self._require_remote(remote_id)
                    self._require_midea(remote_id)
                    continue
                if step.type == "climate_temp":
                    remote_id = str(step.params["remote_id"])
                    if remote_id in checked_remotes:
                        continue
                    checked_remotes.add(remote_id)
                    self._require_remote(remote_id)
                    self._require_midea(remote_id)
            for profile_id in follows:
                self._require_same_room(profile_id, commanded)

    def _prove_trigger(self, trigger: TriggerDraft) -> None:
        """Reject a time the records themselves would refuse, before any write.

        Saving used to insert the routine and delete the old steps first, so a
        temperature of 20.5 left an empty routine that later reported success
        without sending anything.
        """
        RoutineTrigger(
            id="check",
            routine_id="check",
            type="time",
            weekdays=tuple(trigger.weekdays),
            hour=trigger.hour,
            minute=trigger.minute,
        )
        for position, step in enumerate(trigger.steps):
            RoutineStep(
                id=f"check-{position}",
                trigger_id="check",
                position=position,
                type=step.type,
                params=dict(step.params),
            )

    def _require_same_room(self, profile_id: str, remote_ids: Sequence[str]) -> None:
        """A time that commands one air conditioner cannot follow a different one.

        Two rooms on two Broadlinks must stay apart. A Follow Me profile with no
        saved remote may still follow the only climate on its own Broadlink.
        """
        if not remote_ids:
            return
        profile = self._database.get_profile(profile_id)
        if profile is None:
            raise ValidationError(
                "errors.follow_me.missing",
                "The Follow Me profile does not exist",
            )
        for remote_id in remote_ids:
            remote = self._require_remote(remote_id)
            same_device = remote.device_id == profile.device_id
            same_remote = profile.remote_id is None or profile.remote_id == remote.id
            if same_device and same_remote:
                return
        raise ValidationError(
            "errors.routine.room",
            "Follow Me has to stay on the air conditioner commanded at this time",
        )

    def _require_remote(self, remote_id: str) -> Remote:
        remote = self._database.get_remote(remote_id)
        if remote is None:
            raise ValidationError("errors.remote.not_found", "The remote does not exist")
        return remote

    def _require_button(self, remote_id: str, name: str) -> None:
        if not any(code.name == name for code in self._database.list_codes(remote_id)):
            raise ValidationError(
                "errors.routine.button",
                f"The remote has no learned button called {name}",
            )

    def _require_midea(self, remote_id: str) -> None:
        for code in self._database.list_codes(remote_id):
            if is_midea_active_frame(frame_from_hex(code.frame_hex)):
                return
        raise ValidationError(
            "errors.routine.no_midea",
            "This remote has no Midea command that turns the air conditioner on",
        )

    def tick(self, now: datetime | None = None) -> list[RoutineRun]:
        with self._gate:
            return self._tick(now)

    def _tick(self, now: datetime | None) -> list[RoutineRun]:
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
            if decision is None:
                continue
            slot_date, should_run = decision
            if not should_run:
                self._database.put_slot(routine.id, trigger.id, slot_date, "skipped")
                finished.append(self._save_run(routine, "skipped", None, now))
                continue
            finished.append(self._execute(routine, trigger, slot_date, now))
        return finished

    def _decision(
        self,
        routine: Routine,
        trigger: RoutineTrigger,
        local: datetime,
        zone: ZoneInfo,
    ) -> tuple[str, bool] | None:
        """The occurrence this trigger is about right now, and whether it should run.

        The occurrence is the most recent scheduled moment at or before `local`, so a
        tick just after midnight still belongs to last night's 23:50 routine.
        """
        occurrence = self._occurrence(trigger, local, zone)
        if occurrence is None:
            return None
        day, scheduled, exists = occurrence
        slot_date = day.isoformat()
        if self._database.get_slot(routine.id, trigger.id, slot_date) is not None:
            return None
        if not exists:
            return (slot_date, False)
        # Same tzinfo ignores fold, so the repeated hour must be compared in UTC.
        delay = _utc(local) - _utc(scheduled)
        window = self._window(routine)
        if delay <= window:
            return (slot_date, True)
        if delay > MISSED_HORIZON:
            # Too old to be news: do not fill the history with stale misses.
            return None
        return (slot_date, False)

    def _occurrence(
        self,
        trigger: RoutineTrigger,
        local: datetime,
        zone: ZoneInfo,
    ) -> tuple[date, datetime, bool] | None:
        for offset in range(LOOKBACK_DAYS):
            day = local.date() - timedelta(days=offset)
            if day.weekday() not in trigger.weekdays:
                continue
            scheduled, exists = _scheduled(day, trigger.hour, trigger.minute, zone)
            if _utc(scheduled) <= _utc(local):
                return (day, scheduled, exists)
        return None

    def _execute(
        self,
        routine: Routine,
        trigger: RoutineTrigger,
        slot_date: str,
        now: datetime,
    ) -> RoutineRun:
        enabled_now: list[str] = []
        outcome: RunOutcome = "success"
        detail: str | None = None
        try:
            for step in self._database.list_steps(trigger.id):
                self._run_step(step, enabled_now)
        except Exception as exc:
            for profile_id in enabled_now:
                try:
                    self._disable(profile_id)
                except Exception:
                    continue
            outcome = "failed"
            detail = str(exc)
        self._database.put_slot(routine.id, trigger.id, slot_date, outcome)
        run = self._save_run(routine, outcome, detail, now)
        self._publish(routine, run)
        return run

    def _run_step(self, step: RoutineStep, enabled_now: list[str]) -> None:
        if step.type == "send_code":
            self._send(str(step.params["code_id"]))
            return
        if step.type == "send_code_name":
            if self._send_named is None:
                raise RuntimeError("Sending a code by name is not available")
            self._send_named(str(step.params["remote_id"]), str(step.params["name"]))
            return
        if step.type == "climate_step":
            if self._step_temperature is None:
                raise RuntimeError("A relative temperature step is not available")
            self._step_temperature(str(step.params["remote_id"]), int(str(step.params["delta_c"])))
            return
        if step.type == "climate_temp":
            if self._send_temperature is None:
                raise RuntimeError("Sending a temperature is not available")
            self._send_temperature(
                str(step.params["remote_id"]), int(str(step.params["temperature_c"]))
            )
            return
        if step.type == "wait":
            self._wait(int(str(step.params["seconds"])))
            return
        profile_id = str(step.params["profile_id"])
        if step.type == "follow_me_enable":
            current = self._database.get_profile(profile_id)
            was_on = current is not None and current.enabled
            self._enable(profile_id)
            if not was_on:
                enabled_now.append(profile_id)
            if self._activate is not None:
                self._activate(profile_id)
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

    def _publish(self, routine: Routine, run: RoutineRun) -> None:
        if self._events is None:
            return
        self._events.publish(
            {
                "type": "routine.ran" if run.outcome != "skipped" else "routine.skipped",
                "routine_id": routine.id,
                "name": routine.name,
                "outcome": run.outcome,
                **({"detail": run.error_detail} if run.error_detail else {}),
            }
        )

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
