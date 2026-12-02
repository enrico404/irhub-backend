from datetime import datetime

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from app.domain.errors import Unauthorized
from app.domain.records import Device
from app.services.devices import DeviceService


def require_access(request: Request) -> None:
    expected = request.app.state.settings.access_token
    if expected is None:
        return
    header = request.headers.get("authorization")
    if header != f"Bearer {expected}":
        raise Unauthorized()


router = APIRouter(prefix="/devices", dependencies=[Depends(require_access)])


class DiscoverRequest(BaseModel):
    timeout: float = 5


class DiscoveredDeviceResponse(BaseModel):
    ip: str
    mac: str
    devtype: int
    model: str
    name: str
    locked: bool


class CreateDeviceRequest(BaseModel):
    ip: str
    name: str


class UpdateDeviceRequest(BaseModel):
    name: str


class DeviceResponse(BaseModel):
    id: str
    name: str
    ip: str
    mac: str
    model: str
    devtype: int
    auth_state: str
    last_seen_at: datetime | None
    created_at: datetime


class ConnectionResponse(BaseModel):
    online: bool


class ProvisionRequest(BaseModel):
    ssid: str = Field(min_length=1)
    password: str
    security: int = 3


def _service(request: Request) -> DeviceService:
    service: DeviceService = request.app.state.devices
    return service


def _device_response(device: Device) -> DeviceResponse:
    return DeviceResponse(
        id=device.id,
        name=device.name,
        ip=device.ip,
        mac=device.mac,
        model=device.model,
        devtype=device.devtype,
        auth_state=device.auth_state,
        last_seen_at=device.last_seen_at,
        created_at=device.created_at,
    )


@router.get("")
def list_devices(request: Request) -> list[DeviceResponse]:
    return [_device_response(device) for device in _service(request).list_devices()]


@router.post("/discover")
def discover_devices(
    body: DiscoverRequest,
    request: Request,
) -> list[DiscoveredDeviceResponse]:
    found = _service(request).discover(body.timeout)
    return [
        DiscoveredDeviceResponse(
            ip=item.ip,
            mac=item.mac,
            devtype=item.devtype,
            model=item.model,
            name=item.name,
            locked=item.locked,
        )
        for item in found
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_device(body: CreateDeviceRequest, request: Request) -> DeviceResponse:
    device = _service(request).add_device(ip=body.ip, name=body.name)
    return _device_response(device)


@router.patch("/{device_id}")
def update_device(device_id: str, body: UpdateDeviceRequest, request: Request) -> DeviceResponse:
    device = _service(request).update_device(device_id, name=body.name)
    return _device_response(device)


@router.post("/{device_id}/test")
def test_device(device_id: str, request: Request) -> ConnectionResponse:
    return ConnectionResponse(online=_service(request).test_connection(device_id))


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_device(device_id: str, request: Request) -> None:
    _service(request).delete_device(device_id)


@router.post("/provision-wifi")
def provision_wifi(body: ProvisionRequest, request: Request) -> dict[str, bool]:
    _service(request).provision_wifi(ssid=body.ssid, password=body.password, security=body.security)
    return {"accepted": True}
