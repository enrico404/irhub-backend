from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel

from app.api.devices import require_access
from app.domain.records import CodecType, FollowMeMode, FollowMeProfile
from app.services.follow_me import FollowMeEngine, FollowMeStatus
from app.services.frame_analysis import analyze_frames, parse_frame_hex

router = APIRouter(dependencies=[Depends(require_access)])


class CodecBody(BaseModel):
    name: str
    type: CodecType
    config: dict[str, object]


class CodecResponse(BaseModel):
    id: str
    name: str
    type: str


class ProfileBody(BaseModel):
    name: str
    device_id: str
    sensor_id: str
    codec_id: str
    interval_seconds: int = 60
    stale_after_seconds: int = 900
    temp_min_c: float = -10
    temp_max_c: float = 50
    activation_code_id: str | None = None
    mode: FollowMeMode = "dry_run"
    enabled: bool = False
    fallback_code_id: str | None = None
    remote_id: str | None = None


class ProfileResponse(BaseModel):
    id: str
    name: str
    device_id: str
    sensor_id: str
    codec_id: str
    interval_seconds: int
    stale_after_seconds: int
    temp_min_c: float
    temp_max_c: float
    activation_code_id: str | None
    mode: str
    enabled: bool
    fallback_code_id: str | None
    remote_id: str | None = None


class StatusResponse(BaseModel):
    profile_id: str
    state: str
    detail: str | None
    health: str = "off"
    sensor_c: float | None = None
    reported_c: float | None = None
    sent_at: str | None = None
    activated_at: str | None = None


class CaptureBody(BaseModel):
    label: str | None = None
    hex: str
    pulses_us: list[int] | None = None


class AnalyzeBody(BaseModel):
    frames: list[CaptureBody]


class AnalyzeResponse(BaseModel):
    total: int
    checksum_matches: dict[str, int]
    consistent: list[str]
    varying_indexes: list[int]
    pulse_matches: int | None


def _engine(request: Request) -> FollowMeEngine:
    service: FollowMeEngine = request.app.state.follow_me
    return service


@router.post("/codecs", status_code=status.HTTP_201_CREATED)
def create_codec(body: CodecBody, request: Request) -> CodecResponse:
    codec = _engine(request).add_codec(name=body.name, type=body.type, config=body.config)
    return CodecResponse(id=codec.id, name=codec.name, type=codec.type)


@router.get("/follow-me")
def list_profiles(request: Request) -> list[ProfileResponse]:
    return [_profile(item) for item in _engine(request).list_profiles()]


@router.post("/follow-me", status_code=status.HTTP_201_CREATED)
def create_profile(body: ProfileBody, request: Request) -> ProfileResponse:
    profile = _engine(request).add_profile(
        name=body.name,
        device_id=body.device_id,
        sensor_id=body.sensor_id,
        codec_id=body.codec_id,
        interval_seconds=body.interval_seconds,
        stale_after_seconds=body.stale_after_seconds,
        temp_min_c=body.temp_min_c,
        temp_max_c=body.temp_max_c,
        activation_code_id=body.activation_code_id,
        mode=body.mode,
        enabled=body.enabled,
        fallback_code_id=body.fallback_code_id,
        remote_id=body.remote_id,
    )
    return _profile(profile)


@router.delete("/follow-me/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_profile(profile_id: str, request: Request) -> None:
    _engine(request).delete_profile(profile_id)


@router.post("/follow-me/{profile_id}/activate")
def activate_profile(profile_id: str, request: Request) -> StatusResponse:
    return _status(_engine(request).activate(profile_id))


@router.post("/follow-me/{profile_id}/enable")
def enable_profile(profile_id: str, request: Request) -> ProfileResponse:
    return _profile(_engine(request).set_enabled(profile_id, True))


@router.post("/follow-me/{profile_id}/disable")
def disable_profile(profile_id: str, request: Request) -> ProfileResponse:
    return _profile(_engine(request).set_enabled(profile_id, False))


@router.post("/codecs/analyze")
def analyze_captures(body: AnalyzeBody) -> AnalyzeResponse:
    frames = [parse_frame_hex(item.hex) for item in body.frames]
    pulses = [None if item.pulses_us is None else tuple(item.pulses_us) for item in body.frames]
    report = analyze_frames(frames, pulses)
    return AnalyzeResponse(
        total=report.total,
        checksum_matches=report.checksum_matches,
        consistent=report.consistent,
        varying_indexes=report.varying_indexes,
        pulse_matches=report.pulse_matches,
    )


@router.get("/follow-me/status")
def follow_me_status(request: Request) -> list[StatusResponse]:
    return [_status(item) for item in _engine(request).status()]


def _profile(profile: FollowMeProfile) -> ProfileResponse:
    return ProfileResponse(
        id=profile.id,
        name=profile.name,
        device_id=profile.device_id,
        sensor_id=profile.sensor_id,
        codec_id=profile.codec_id,
        interval_seconds=profile.interval_seconds,
        stale_after_seconds=profile.stale_after_seconds,
        temp_min_c=profile.temp_min_c,
        temp_max_c=profile.temp_max_c,
        activation_code_id=profile.activation_code_id,
        mode=profile.mode,
        enabled=profile.enabled,
        fallback_code_id=profile.fallback_code_id,
        remote_id=profile.remote_id,
    )


def _status(item: FollowMeStatus) -> StatusResponse:
    return StatusResponse(
        profile_id=item.profile_id,
        state=item.state,
        detail=item.detail,
        health=item.health,
        sensor_c=item.sensor_c,
        reported_c=item.reported_c,
        sent_at=item.sent_at,
        activated_at=item.activated_at,
    )
