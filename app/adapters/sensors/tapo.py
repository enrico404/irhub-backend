import asyncio
import ipaddress
import logging
import socket
from dataclasses import dataclass
from typing import Protocol

from app.domain.errors import SensorPollFailed, ValidationError

logger = logging.getLogger("irhub")
_HUBS = ("h100", "h110", "h200", "h500")
_HUB_PREFIXES = ("H100", "H110", "H200", "H500")
_TIMEOUT_S = 3
_AUTH_WORDS = ("auth", "credential", "password", "login", "unauthorized")


@dataclass(frozen=True, slots=True)
class TapoChild:
    child_id: str
    name: str
    model: str
    temperature_c: float | None
    humidity_pct: float | None


@dataclass(frozen=True, slots=True)
class TapoHub:
    ip: str
    mac: str
    model: str
    name: str


class TapoReader(Protocol):
    def children(self, host: str, username: str, password: str) -> list[TapoChild]: ...

    def hubs(self, timeout: float) -> list[TapoHub]: ...


class LibraryTapoReader:
    """Reads T310/T315 sensors from a Tapo hub on the local network."""

    def __init__(self) -> None:
        self._models: dict[str, str] = {}

    def children(self, host: str, username: str, password: str) -> list[TapoChild]:
        try:
            found, model = asyncio.run(_children(host, username, password, self._models.get(host)))
        except (SensorPollFailed, ValidationError):
            raise
        except Exception as exc:
            logger.warning("Tapo hub %s failed: %s", host, _public_error(exc, password))
            raise SensorPollFailed() from None
        self._models[host] = model
        return found

    def hubs(self, timeout: float) -> list[TapoHub]:
        try:
            return asyncio.run(_discover_hubs(timeout))
        except Exception as exc:
            logger.warning("Tapo hub search failed: %s", type(exc).__name__)
            return []


def celsius(value: float, unit: object | None) -> float:
    if unit is None:
        return float(value)
    raw = getattr(unit, "value", None)
    text = str(unit if raw is None else raw)
    name = text.rsplit(".", 1)[-1].lower()
    if name in {"f", "fahrenheit"}:
        return (value - 32.0) * 5.0 / 9.0
    return float(value)


def _public_error(exc: BaseException, password: str) -> str:
    text = repr(exc)
    if password:
        text = text.replace(password, "***")
    return text[:400]


def _is_auth(exc: BaseException, password: str) -> bool:
    text = _public_error(exc, password).lower()
    return any(word in text for word in _AUTH_WORDS)


def _child(item: object) -> TapoChild | None:
    model = str(getattr(item, "model", ""))
    if not model.upper().startswith("T31"):
        return None
    raw = getattr(item, "current_temperature", None)
    temperature = (
        None if raw is None else celsius(float(raw), getattr(item, "temperature_unit", None))
    )
    humidity = getattr(item, "current_humidity", None)
    nickname = str(getattr(item, "nickname", "") or "").strip()
    return TapoChild(
        child_id=str(getattr(item, "device_id", "")),
        name=nickname or model,
        model=model,
        temperature_c=temperature,
        humidity_pct=None if humidity is None else float(humidity),
    )


async def _children(
    host: str,
    username: str,
    password: str,
    preferred: str | None,
) -> tuple[list[TapoChild], str]:
    from tapo import ApiClient

    client = ApiClient(username, password, timeout_s=_TIMEOUT_S)
    last: Exception | None = None
    names = list(_HUBS)
    if preferred in names:
        names.remove(preferred)
        names.insert(0, preferred)
    for name in names:
        factory = getattr(client, name, None)
        if factory is None:
            continue
        try:
            hub = await factory(host)
            listed = await hub.get_child_device_list()
        except Exception as exc:
            last = exc
            logger.warning("Tapo %s at %s failed: %s", name, host, _public_error(exc, password))
            if _is_auth(exc, password):
                raise ValidationError(
                    "errors.tapo.auth",
                    "The Tapo account was rejected. Enable third-party compatibility.",
                ) from None
            continue
        return [child for item in listed if (child := _child(item)) is not None], name
    logger.warning(
        "Tapo hub %s was not readable: %s",
        host,
        _public_error(last, password) if last else "none",
    )
    raise SensorPollFailed()


async def _discover_hubs(timeout: float) -> list[TapoHub]:
    seconds = max(1, min(60, int(timeout)))
    scans = await asyncio.gather(
        *(_scan(target, seconds) for target in _broadcast_targets()),
        return_exceptions=True,
    )
    found: list[TapoHub] = []
    seen: set[str] = set()
    for scan in scans:
        if isinstance(scan, BaseException):
            logger.warning("Tapo hub search failed: %s", type(scan).__name__)
            continue
        for hub in scan:
            key = hub.mac or hub.ip
            if key in seen:
                continue
            seen.add(key)
            found.append(hub)
    return found


async def _scan(target: str, seconds: int) -> list[TapoHub]:
    from tapo import ApiClient

    discovery = await ApiClient.discover_devices_raw(target, timeout_s=seconds)
    found: list[TapoHub] = []
    async for item in discovery:
        try:
            result = item.get()
        except Exception as exc:
            logger.warning("Tapo discovery reply skipped: %s", type(exc).__name__)
            continue
        hub = _hub_from_raw(result)
        if hub is not None:
            found.append(hub)
    return found


def _hub_from_raw(result: object) -> TapoHub | None:
    message = getattr(result, "message", None)
    body = message.get("result") if isinstance(message, dict) else None
    if not isinstance(body, dict):
        body = message if isinstance(message, dict) else None
    if not isinstance(body, dict):
        return None
    model_raw = str(body.get("device_model") or "")
    kind = str(body.get("device_type") or "")
    if not _is_hub(model_raw, kind):
        return None
    ip = str(getattr(result, "ip", "") or body.get("ip") or "").strip()
    try:
        address = ipaddress.IPv4Address(ip)
    except ValueError:
        return None
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        return None
    model = model_raw.split("(", 1)[0].strip() or model_raw
    nickname = str(body.get("nickname") or "").strip()
    return TapoHub(
        ip=str(address),
        mac=_mac(body.get("mac")),
        model=model,
        name=nickname or model,
    )


def _is_hub(model: str, device_type: str) -> bool:
    folded = model.upper().split("(", 1)[0].strip()
    if folded.startswith(_HUB_PREFIXES):
        return True
    return "TAPOHUB" in device_type.upper()


def _mac(value: object) -> str:
    text = str(value or "").strip().lower().replace("-", "").replace(":", "")
    if len(text) == 12 and all(character in "0123456789abcdef" for character in text):
        return ":".join(text[index : index + 2] for index in range(0, 12, 2))
    return ""


def _broadcast_targets() -> list[str]:
    targets = ["255.255.255.255"]
    for ip in _local_ipv4s():
        pieces = ip.split(".")
        if len(pieces) == 4:
            targets.append(".".join([*pieces[:3], "255"]))
    unique: list[str] = []
    for target in targets:
        if target not in unique:
            unique.append(target)
    return unique


def _local_ipv4s() -> list[str]:
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    except OSError:
        return []
    unique: list[str] = []
    for ip in found:
        try:
            address = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if address.is_loopback or address.is_unspecified or address.is_link_local:
            continue
        text = str(address)
        if text not in unique:
            unique.append(text)
    return unique
