from datetime import datetime

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel

from app.api.devices import require_access
from app.domain.records import (
    MissedPolicy,
    Routine,
    RoutineRun,
    RoutineStep,
    RoutineTrigger,
    StepType,
)
from app.services.scheduler import Scheduler, StepDraft, TriggerDraft

router = APIRouter(prefix="/routines", dependencies=[Depends(require_access)])


class TriggerBody(BaseModel):
    weekdays: list[int]
    hour: int
    minute: int


class StepBody(BaseModel):
    type: StepType
    params: dict[str, object]


class RoutineBody(BaseModel):
    name: str
    timezone: str = "Europe/Rome"
    missed_policy: MissedPolicy = "skip"
    recover_within_minutes: int | None = None
    enabled: bool = True
    triggers: list[TriggerBody]
    steps: list[StepBody]


class RoutineUpdateBody(BaseModel):
    enabled: bool


class TriggerResponse(BaseModel):
    id: str
    weekdays: list[int]
    hour: int
    minute: int


class StepResponse(BaseModel):
    position: int
    type: str
    params: dict[str, object]


class RunResponse(BaseModel):
    id: str
    outcome: str
    error_detail: str | None
    started_at: datetime


class RoutineResponse(BaseModel):
    id: str
    name: str
    enabled: bool
    timezone: str
    missed_policy: str
    recover_within_minutes: int | None
    triggers: list[TriggerResponse]
    steps: list[StepResponse]
    next_run_at: datetime | None
    recent_runs: list[RunResponse]


def _scheduler(request: Request) -> Scheduler:
    service: Scheduler = request.app.state.scheduler
    return service


@router.get("")
def list_routines(request: Request) -> list[RoutineResponse]:
    scheduler = _scheduler(request)
    return [_routine(scheduler, item) for item in scheduler.list_routines()]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_routine(body: RoutineBody, request: Request) -> RoutineResponse:
    scheduler = _scheduler(request)
    routine = scheduler.add_routine(
        name=body.name,
        timezone=body.timezone,
        missed_policy=body.missed_policy,
        recover_within_minutes=body.recover_within_minutes,
        enabled=body.enabled,
        triggers=_drafts(body.triggers),
        steps=_steps(body.steps),
    )
    return _routine(scheduler, routine)


@router.put("/{routine_id}")
def replace_routine(routine_id: str, body: RoutineBody, request: Request) -> RoutineResponse:
    """Rewrite name, times, and actions without losing the routine's history."""
    scheduler = _scheduler(request)
    routine = scheduler.update_routine(
        routine_id,
        name=body.name,
        timezone=body.timezone,
        missed_policy=body.missed_policy,
        recover_within_minutes=body.recover_within_minutes,
        triggers=_drafts(body.triggers),
        steps=_steps(body.steps),
    )
    return _routine(scheduler, routine)


@router.patch("/{routine_id}")
def update_routine(routine_id: str, body: RoutineUpdateBody, request: Request) -> RoutineResponse:
    scheduler = _scheduler(request)
    return _routine(scheduler, scheduler.set_enabled(routine_id, body.enabled))


@router.get("/{routine_id}/triggers")
def list_triggers(routine_id: str, request: Request) -> list[TriggerResponse]:
    return [_trigger(item) for item in _scheduler(request).triggers(routine_id)]


@router.get("/{routine_id}/steps")
def list_steps(routine_id: str, request: Request) -> list[StepResponse]:
    return [_step(item) for item in _scheduler(request).steps(routine_id)]


@router.get("/{routine_id}/runs")
def list_runs(routine_id: str, request: Request) -> list[RunResponse]:
    return [_run(item) for item in _scheduler(request).runs(routine_id)]


@router.delete("/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_routine(routine_id: str, request: Request) -> None:
    _scheduler(request).delete_routine(routine_id)


def _drafts(triggers: list[TriggerBody]) -> list[TriggerDraft]:
    return [
        TriggerDraft(weekdays=tuple(item.weekdays), hour=item.hour, minute=item.minute)
        for item in triggers
    ]


def _steps(steps: list[StepBody]) -> list[StepDraft]:
    return [StepDraft(type=item.type, params=item.params) for item in steps]


def _routine(scheduler: Scheduler, routine: Routine) -> RoutineResponse:
    detail = scheduler.detail(routine)
    return RoutineResponse(
        id=routine.id,
        name=routine.name,
        enabled=routine.enabled,
        timezone=routine.timezone,
        missed_policy=routine.missed_policy,
        recover_within_minutes=routine.recover_within_minutes,
        triggers=[_trigger(item) for item in detail.triggers],
        steps=[_step(item) for item in detail.steps],
        next_run_at=detail.next_run_at,
        recent_runs=[_run(item) for item in detail.recent_runs],
    )


def _trigger(trigger: RoutineTrigger) -> TriggerResponse:
    return TriggerResponse(
        id=trigger.id,
        weekdays=list(trigger.weekdays),
        hour=trigger.hour,
        minute=trigger.minute,
    )


def _step(step: RoutineStep) -> StepResponse:
    return StepResponse(position=step.position, type=step.type, params=dict(step.params))


def _run(run: RoutineRun) -> RunResponse:
    return RunResponse(
        id=run.id,
        outcome=run.outcome,
        error_detail=run.error_detail,
        started_at=run.started_at,
    )
