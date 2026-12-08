from datetime import datetime

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from app.api.devices import require_access
from app.domain.records import Code, Remote
from app.services.remotes import ImportedCode, RemoteService

router = APIRouter(dependencies=[Depends(require_access)])


class RemoteRequest(BaseModel):
    name: str
    icon: str = "remote"
    brand: str = "midea"


class RemoteResponse(BaseModel):
    id: str
    device_id: str
    name: str
    icon: str
    sort_order: int
    sensor_id: str | None = None
    target_c: int = 22
    fan_level: str = "auto"
    power: str = "unknown"
    brand: str = "midea"


class RemoteUpdateRequest(BaseModel):
    name: str | None = None
    sensor_id: str | None = None
    clear_sensor: bool = False
    target_c: int | None = Field(default=None, ge=16, le=30)
    fan_level: str | None = None
    brand: str | None = None


class CloneRemoteRequest(BaseModel):
    name: str
    device_id: str
    sensor_id: str


class CloneRemoteResponse(RemoteResponse):
    follow_profile_id: str | None = None


class LearnRequest(BaseModel):
    name: str
    timeout: float = Field(default=30, ge=1, le=600)


class CodeResponse(BaseModel):
    id: str
    remote_id: str
    name: str
    frame_hex: str
    pulses_us: list[int]
    label: str | None
    created_at: datetime


class ImportedCodeRequest(BaseModel):
    name: str
    frame_hex: str
    label: str | None = None


class ImportRequest(BaseModel):
    codes: list[ImportedCodeRequest] = Field(max_length=500)


class RawSendRequest(BaseModel):
    frame_hex: str
    remote_id: str | None = None
    name: str | None = None


def _service(request: Request) -> RemoteService:
    service: RemoteService = request.app.state.remotes
    return service


def _remote(remote: Remote) -> RemoteResponse:
    return RemoteResponse(
        id=remote.id,
        device_id=remote.device_id,
        name=remote.name,
        icon=remote.icon,
        sort_order=remote.sort_order,
        sensor_id=remote.sensor_id,
        target_c=remote.target_c,
        fan_level=remote.fan_level,
        power=remote.power,
        brand=remote.brand,
    )


def _code(code: Code) -> CodeResponse:
    return CodeResponse(
        id=code.id,
        remote_id=code.remote_id,
        name=code.name,
        frame_hex=code.frame_hex,
        pulses_us=list(code.pulses_us),
        label=code.label,
        created_at=code.created_at,
    )


@router.get("/devices/{device_id}/remotes")
def list_remotes(device_id: str, request: Request) -> list[RemoteResponse]:
    return [_remote(item) for item in _service(request).list_remotes(device_id)]


@router.post("/devices/{device_id}/remotes", status_code=status.HTTP_201_CREATED)
def create_remote(device_id: str, body: RemoteRequest, request: Request) -> RemoteResponse:
    remote = _service(request).add_remote(
        device_id, name=body.name, icon=body.icon, brand=body.brand
    )
    return _remote(remote)


@router.patch("/remotes/{remote_id}")
def update_remote(remote_id: str, body: RemoteUpdateRequest, request: Request) -> RemoteResponse:
    return _remote(
        _service(request).update_remote(
            remote_id,
            name=body.name,
            sensor_id=body.sensor_id,
            clear_sensor=body.clear_sensor,
            target_c=body.target_c,
            fan_level=body.fan_level,
            brand=body.brand,
        )
    )


@router.delete("/remotes/{remote_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_remote(remote_id: str, request: Request) -> None:
    _service(request).delete_remote(remote_id)


@router.post("/remotes/{remote_id}/clone", status_code=status.HTTP_201_CREATED)
def clone_remote(remote_id: str, body: CloneRemoteRequest, request: Request) -> CloneRemoteResponse:
    cloned = _service(request).clone_remote(
        remote_id,
        name=body.name,
        device_id=body.device_id,
        sensor_id=body.sensor_id,
    )
    remote = _remote(cloned.remote)
    return CloneRemoteResponse(
        id=remote.id,
        device_id=remote.device_id,
        name=remote.name,
        icon=remote.icon,
        sort_order=remote.sort_order,
        sensor_id=remote.sensor_id,
        target_c=remote.target_c,
        fan_level=remote.fan_level,
        power=remote.power,
        brand=remote.brand,
        follow_profile_id=cloned.follow_profile_id,
    )


@router.get("/remotes/{remote_id}/codes")
def list_codes(remote_id: str, request: Request) -> list[CodeResponse]:
    return [_code(item) for item in _service(request).list_codes(remote_id)]


@router.post("/remotes/{remote_id}/learn", status_code=status.HTTP_201_CREATED)
def learn_code(remote_id: str, body: LearnRequest, request: Request) -> CodeResponse:
    code = _service(request).learn(remote_id, name=body.name, timeout=body.timeout)
    return _code(code)


@router.post("/remotes/{remote_id}/learn/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_learn(remote_id: str, request: Request) -> None:
    _service(request).cancel_learn(remote_id)


@router.get("/remotes/{remote_id}/export")
def export_codes(remote_id: str, request: Request) -> list[CodeResponse]:
    return [_code(item) for item in _service(request).export_codes(remote_id)]


@router.post("/remotes/{remote_id}/import", status_code=status.HTTP_201_CREATED)
def import_codes(remote_id: str, body: ImportRequest, request: Request) -> list[CodeResponse]:
    imported = [
        ImportedCode(name=item.name, frame_hex=item.frame_hex, label=item.label)
        for item in body.codes
    ]
    return [_code(item) for item in _service(request).import_codes(remote_id, imported)]


@router.post("/codes/{code_id}/send", status_code=status.HTTP_204_NO_CONTENT)
def send_code(code_id: str, request: Request) -> None:
    _service(request).send_code(code_id)


@router.delete("/codes/{code_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_code(code_id: str, request: Request) -> None:
    _service(request).delete_code(code_id)


@router.post("/devices/{device_id}/send", status_code=status.HTTP_204_NO_CONTENT)
def send_raw(device_id: str, body: RawSendRequest, request: Request) -> None:
    _service(request).send_raw(
        device_id,
        body.frame_hex,
        remote_id=body.remote_id,
        name=body.name,
    )
