import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from app.domain.errors import PublicBindError, SettingsError, UnknownDriverError

DriverName = Literal["fake", "real"]

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})
_PUBLIC_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_DEFAULT_DATABASE_PATH = "data/irhub.sqlite3"


@dataclass(frozen=True, slots=True)
class Settings:
    host: str
    port: int
    allow_public_bind: bool
    database_path: str
    access_token: str | None
    broadlink_driver: DriverName
    log_level: str
    wifi_provisioning: bool
    status_interval_seconds: int
    sensor_retention_days: int


def settings_from_mapping(values: Mapping[str, str]) -> Settings:
    if "ALLOW_PUBLIC_BIND" in values:
        allow_public_bind = _parse_bool(values["ALLOW_PUBLIC_BIND"], name="ALLOW_PUBLIC_BIND")
    else:
        allow_public_bind = True
    default_host = "0.0.0.0" if allow_public_bind else "127.0.0.1"
    return Settings(
        host=_parse_host(values.get("HOST", default_host), allow_public_bind=allow_public_bind),
        port=_parse_port(values.get("PORT", "8000")),
        allow_public_bind=allow_public_bind,
        database_path=_parse_database_path(values.get("DATABASE_PATH", _DEFAULT_DATABASE_PATH)),
        access_token=_parse_token(values.get("ACCESS_TOKEN", "")),
        broadlink_driver=_parse_driver(values.get("BROADLINK_DRIVER", "fake")),
        log_level=_parse_log_level(values.get("LOG_LEVEL", "INFO")),
        wifi_provisioning=_parse_bool(
            values.get("WIFI_PROVISIONING", "1"),
            name="WIFI_PROVISIONING",
        ),
        status_interval_seconds=_parse_positive_int(
            values.get("STATUS_INTERVAL_SECONDS", "30"),
            name="STATUS_INTERVAL_SECONDS",
        ),
        sensor_retention_days=_parse_positive_int(
            values.get("SENSOR_RETENTION_DAYS", "30"),
            name="SENSOR_RETENTION_DAYS",
        ),
    )


def _parse_bool(value: str, *, name: str) -> bool:
    normalized = value.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise SettingsError(f"{name} must be a boolean, got {value!r}")


def _parse_host(value: str, *, allow_public_bind: bool) -> str:
    host = value.strip()
    if not host:
        raise SettingsError("HOST is empty")
    if _is_unspecified(host) and not allow_public_bind:
        raise PublicBindError(
            f"Refusing to listen on all interfaces. Set ALLOW_PUBLIC_BIND=1 to allow HOST={host}"
        )
    return host


def _is_unspecified(host: str) -> bool:
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    candidate = candidate.split("%", 1)[0]
    try:
        return bool(ipaddress.ip_address(candidate).is_unspecified)
    except ValueError:
        return candidate in _PUBLIC_HOSTS


def _parse_positive_int(value: str, *, name: str) -> int:
    stripped = value.strip()
    if not stripped.isdigit():
        raise SettingsError(f"{name} must be a positive integer, got {value!r}")
    parsed = int(stripped)
    if parsed < 1:
        raise SettingsError(f"{name} must be a positive integer, got {value!r}")
    return parsed


def _parse_port(value: str) -> int:
    stripped = value.strip()
    if not stripped.isdigit():
        raise SettingsError(f"PORT must be an integer between 1 and 65535, got {value!r}")
    port = int(stripped)
    if port < 1 or port > 65535:
        raise SettingsError(f"PORT must be an integer between 1 and 65535, got {value!r}")
    return port


def _parse_token(value: str) -> str | None:
    token = value.strip()
    return token or None


def _parse_driver(value: str) -> DriverName:
    normalized = value.strip().lower()
    if normalized == "fake":
        return "fake"
    if normalized == "real":
        return "real"
    raise UnknownDriverError(normalized)


def _parse_log_level(value: str) -> str:
    level = value.strip().upper()
    if level not in _LOG_LEVELS:
        allowed = ", ".join(sorted(_LOG_LEVELS))
        raise SettingsError(f"LOG_LEVEL must be one of {allowed}, got {value!r}")
    return level


def _parse_database_path(value: str) -> str:
    path = value.strip()
    return path or _DEFAULT_DATABASE_PATH
