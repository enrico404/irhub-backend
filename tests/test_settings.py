import logging

import pytest

from app.adapters.storage import Database
from app.config import load_settings
from app.domain.errors import PublicBindError, SettingsError, UnknownDriverError
from app.domain.settings import settings_from_mapping
from app.main import create_app, serve


def test_defaults_listen_on_the_lan_with_the_fake_driver() -> None:
    settings = settings_from_mapping({})

    assert settings.host == "0.0.0.0"
    assert settings.port == 8000
    assert settings.allow_public_bind is True
    assert settings.database_path == "data/irhub.sqlite3"
    assert settings.access_token is None
    assert settings.broadlink_driver == "fake"
    assert settings.log_level == "INFO"
    assert settings.wifi_provisioning is True
    assert settings.status_interval_seconds == 30
    assert settings.sensor_retention_days == 30


def test_wildcard_ipv4_host_is_refused_when_public_bind_is_off() -> None:
    with pytest.raises(PublicBindError, match="ALLOW_PUBLIC_BIND"):
        settings_from_mapping({"HOST": "0.0.0.0", "ALLOW_PUBLIC_BIND": "0"})


@pytest.mark.parametrize("host", ["::", "[::]", "::0", "0:0:0:0:0:0:0:0", "0000::"])
def test_wildcard_ipv6_host_is_refused_when_public_bind_is_off(host: str) -> None:
    with pytest.raises(PublicBindError, match="ALLOW_PUBLIC_BIND"):
        settings_from_mapping({"HOST": host, "ALLOW_PUBLIC_BIND": "0"})


@pytest.mark.parametrize("flag", ["1", "true", "YES", "on"])
def test_public_bind_is_allowed_only_with_an_explicit_flag(flag: str) -> None:
    settings = settings_from_mapping({"HOST": "0.0.0.0", "ALLOW_PUBLIC_BIND": flag})

    assert settings.host == "0.0.0.0"
    assert settings.allow_public_bind is True


@pytest.mark.parametrize("flag", ["0", "false", "no", "off", ""])
def test_public_bind_flag_can_stay_disabled(flag: str) -> None:
    settings = settings_from_mapping({"ALLOW_PUBLIC_BIND": flag})

    assert settings.allow_public_bind is False
    assert settings.host == "127.0.0.1"


def test_public_bind_flag_must_be_a_known_boolean() -> None:
    with pytest.raises(SettingsError):
        settings_from_mapping({"ALLOW_PUBLIC_BIND": "maybe"})


def test_blank_host_is_rejected() -> None:
    with pytest.raises(SettingsError):
        settings_from_mapping({"HOST": "   "})


def test_host_and_port_are_stripped() -> None:
    settings = settings_from_mapping({"HOST": " 127.0.0.1 ", "PORT": " 9000 "})

    assert settings.host == "127.0.0.1"
    assert settings.port == 9000


@pytest.mark.parametrize("port", ["0", "65536", "-1", "80.5", "abc", ""])
def test_port_must_be_an_integer_between_1_and_65535(port: str) -> None:
    with pytest.raises(SettingsError):
        settings_from_mapping({"PORT": port})


@pytest.mark.parametrize("value", ["0", "later"])
def test_status_interval_must_be_a_positive_integer(value: str) -> None:
    with pytest.raises(SettingsError, match="STATUS_INTERVAL_SECONDS"):
        settings_from_mapping({"STATUS_INTERVAL_SECONDS": value})


def test_wifi_provisioning_is_on_unless_turned_off() -> None:
    assert settings_from_mapping({}).wifi_provisioning is True
    assert settings_from_mapping({"WIFI_PROVISIONING": "0"}).wifi_provisioning is False
    assert settings_from_mapping({"WIFI_PROVISIONING": "yes"}).wifi_provisioning is True


def test_blank_token_means_unconfigured() -> None:
    assert settings_from_mapping({"ACCESS_TOKEN": "   "}).access_token is None


def test_token_keeps_internal_spaces() -> None:
    settings = settings_from_mapping({"ACCESS_TOKEN": " local secret "})

    assert settings.access_token == "local secret"


@pytest.mark.parametrize(("raw", "expected"), [("fake", "fake"), (" REAL ", "real")])
def test_driver_name_is_normalized(raw: str, expected: str) -> None:
    assert settings_from_mapping({"BROADLINK_DRIVER": raw}).broadlink_driver == expected


def test_unknown_driver_is_rejected() -> None:
    with pytest.raises(UnknownDriverError):
        settings_from_mapping({"BROADLINK_DRIVER": "cloud"})


@pytest.mark.parametrize("level", ["debug", "INFO", "Warning", "error", "CRITICAL"])
def test_log_level_is_canonicalized(level: str) -> None:
    assert settings_from_mapping({"LOG_LEVEL": level}).log_level == level.upper()


def test_unknown_log_level_is_rejected() -> None:
    with pytest.raises(SettingsError):
        settings_from_mapping({"LOG_LEVEL": "verbose"})


def test_blank_database_path_falls_back_to_the_default() -> None:
    settings = settings_from_mapping({"DATABASE_PATH": "  "})

    assert settings.database_path == "data/irhub.sqlite3"


def test_dotenv_fills_values_missing_from_the_environment(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text('PORT=9001\nACCESS_TOKEN="local secret"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    settings = load_settings()

    assert settings.port == 9001
    assert settings.access_token == "local secret"


def test_process_environment_overrides_dotenv(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("PORT=9001\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PORT", "9002")

    assert load_settings().port == 9002


def test_explicit_mapping_does_not_read_dotenv(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("PORT=9001\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert load_settings({}).port == 8000


def test_serve_starts_uvicorn_on_the_configured_address(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr("app.main.uvicorn.run", fake_run)

    serve(settings_from_mapping({"PORT": "9000", "LOG_LEVEL": "WARNING"}))

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9000
    assert captured["log_level"] == "warning"
    app = captured["app"]
    assert hasattr(app, "state")
    app.state.database.close()


def test_create_app_warns_when_the_token_is_missing(caplog: pytest.LogCaptureFixture) -> None:
    database = Database(":memory:")
    with caplog.at_level(logging.WARNING, logger="irhub"):
        create_app(settings_from_mapping({}), database=database)

    assert "ACCESS_TOKEN" in caplog.text
    database.close()


def test_create_app_stays_quiet_when_the_token_is_set(caplog: pytest.LogCaptureFixture) -> None:
    database = Database(":memory:")
    with caplog.at_level(logging.WARNING, logger="irhub"):
        create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)

    assert "ACCESS_TOKEN" not in caplog.text
    database.close()


def test_the_server_has_a_websocket_implementation() -> None:
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol

    assert AutoWebSocketsProtocol is not None
