from datetime import datetime

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel

from app.api.devices import require_access
from app.domain.records import (
    MissedPolicy,
    Routine,
    RoutineRun,
    RoutineStep,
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


class RoutineResponse(BaseModel):
    id: str
    name: str
    enabled: bool
    timezone: str
    missed_policy: str
    recover_within_minutes: int | None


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


def _scheduler(request: Request) -> Scheduler:
    service: Scheduler = request.app.state.scheduler
    return service


@router.get("")
def list_routines(request: Request) -> list[RoutineResponse]:
    return [_routine(item) for item in _scheduler(request).list_routines()]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_routine(body: RoutineBody, request: Request) -> RoutineResponse:
    routine = _scheduler(request).add_routine(
        name=body.name,
        timezone=body.timezone,
        missed_policy=body.missed_policy,
        recover_within_minutes=body.recover_within_minutes,
        enabled=body.enabled,
        triggers=[
            TriggerDraft(weekdays=tuple(item.weekdays), hour=item.hour, minute=item.minute)
            for item in body.triggers
        ],
        steps=[StepDraft(type=item.type, params=item.params) for item in body.steps],
    )
    return _routine(routine)


@router.get("/{routine_id}/triggers")
def list_triggers(routine_id: str, request: Request) -> list[TriggerResponse]:
    return [
        TriggerResponse(
            id=item.id, weekdays=list(item.weekdays), hour=item.hour, minute=item.minute
        )
        for item in _scheduler(request).triggers(routine_id)
    ]


@router.get("/{routine_id}/steps")
def list_steps(routine_id: str, request: Request) -> list[StepResponse]:
    return [_step(item) for item in _scheduler(request).steps(routine_id)]


@router.get("/{routine_id}/runs")
def list_runs(routine_id: str, request: Request) -> list[RunResponse]:
    return [_run(item) for item in _scheduler(request).runs(routine_id)]


@router.delete("/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_routine(routine_id: str, request: Request) -> None:
    _scheduler(request).delete_routine(routine_id)


def _routine(routine: Routine) -> RoutineResponse:
    return RoutineResponse(
        id=routine.id,
        name=routine.name,
        enabled=routine.enabled,
        timezone=routine.timezone,
        missed_policy=routine.missed_policy,
        recover_within_minutes=routine.recover_within_minutes,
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
