import logging

import pytest

from app.adapters.sensors.tapo import LibraryTapoReader, celsius
from app.domain.errors import SensorPollFailed, ValidationError


class _Unit:
    def __str__(self) -> str:
        return "TemperatureUnit.Fahrenheit"


def test_fahrenheit_enum_names_become_celsius() -> None:
    assert celsius(71.0, _Unit()) == pytest.approx(21.6666667)
    assert celsius(21.0, "celsius") == 21.0


class _Child:
    model = "T310"
    device_id = "child-1"
    nickname = "Soggiorno"
    current_temperature = 21.5
    temperature_unit = "c"
    current_humidity = 40


class _Hub:
    async def get_child_device_list(self) -> list[object]:
        return [_Child()]


def _install(monkeypatch: pytest.MonkeyPatch, client: type) -> None:
    monkeypatch.setattr("tapo.ApiClient", client)


def test_the_reader_stops_after_the_matching_hub_and_remembers_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[str] = []

    class Client:
        def __init__(self, username: str, password: str, timeout_s: float = 8) -> None:
            assert timeout_s <= 3
            assert password

        async def h100(self, host: str) -> object:
            tried.append("h100")
            raise TimeoutError("timed out")

        async def h110(self, host: str) -> object:
            tried.append("h110")
            raise TimeoutError("timed out")

        async def h200(self, host: str) -> object:
            tried.append("h200")
            return _Hub()

        async def h500(self, host: str) -> object:
            tried.append("h500")
            raise AssertionError(host)

    _install(monkeypatch, Client)
    reader = LibraryTapoReader()
    found = reader.children("192.168.1.50", "casa@example.com", "secret-tapo")
    assert found[0].temperature_c == 21.5
    assert tried == ["h100", "h110", "h200"]

    tried.clear()
    reader.children("192.168.1.50", "casa@example.com", "secret-tapo")
    assert tried == ["h200"]


def test_a_rejected_tapo_login_is_reported_without_the_password(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Client:
        def __init__(self, username: str, password: str, timeout_s: float = 8) -> None:
            self.password = password

        async def h100(self, host: str) -> object:
            raise Exception(f"Invalid authentication for {self.password}")

        async def h110(self, host: str) -> object:
            raise AssertionError(host)

        async def h200(self, host: str) -> object:
            raise AssertionError(host)

        async def h500(self, host: str) -> object:
            raise AssertionError(host)

    _install(monkeypatch, Client)
    reader = LibraryTapoReader()
    with caplog.at_level(logging.WARNING), pytest.raises(ValidationError) as caught:
        reader.children("192.168.1.50", "casa@example.com", "secret-tapo")

    assert caught.value.translation_key == "errors.tapo.auth"
    assert "secret-tapo" not in caplog.text


def test_network_search_keeps_hubs_and_ignores_plugs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class _Raw:
        def __init__(self, ip: str, message: dict[str, object]) -> None:
            self.ip = ip
            self.message = message

        def get(self) -> "_Raw":
            return self

    class _Scan:
        def __init__(self, items: list[_Raw]) -> None:
            self._items = items

        def __aiter__(self) -> "_Scan":
            return self

        async def __anext__(self) -> _Raw:
            if not self._items:
                raise StopAsyncIteration
            return self._items.pop(0)

    async def discover_devices_raw(target: str, timeout_s: int = 10) -> _Scan:
        seen.append(f"{target}:{timeout_s}")
        if target != "255.255.255.255":
            return _Scan([])
        return _Scan(
            [
                _Raw(
                    "192.168.1.71",
                    {
                        "result": {
                            "device_type": "SMART.TAPOPLUG",
                            "device_model": "P110(EU)",
                            "mac": "AA-BB-CC-DD-EE-01",
                        }
                    },
                ),
                _Raw(
                    "192.168.1.84",
                    {
                        "result": {
                            "device_type": "SMART.TAPOHUB",
                            "device_model": "H100(EU)",
                            "mac": "AABBCCDDEE02",
                        }
                    },
                ),
            ]
        )

    monkeypatch.setattr("tapo.ApiClient.discover_devices_raw", discover_devices_raw)
    found = LibraryTapoReader().hubs(5)

    assert [item.ip for item in found] == ["192.168.1.84"]
    assert found[0].model == "H100"
    assert found[0].mac == "aa:bb:cc:dd:ee:02"
    assert "255.255.255.255:5" in seen


def test_an_unreachable_hub_stays_a_poll_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def __init__(self, username: str, password: str, timeout_s: float = 8) -> None:
            return None

        async def h100(self, host: str) -> object:
            raise TimeoutError(f"timed out {host}")

        async def h110(self, host: str) -> object:
            raise TimeoutError("timed out")

        async def h200(self, host: str) -> object:
            raise TimeoutError("timed out")

        async def h500(self, host: str) -> object:
            raise TimeoutError("timed out")

    _install(monkeypatch, Client)
    with pytest.raises(SensorPollFailed):
        LibraryTapoReader().children("192.0.2.77", "casa@example.com", "secret-tapo")
