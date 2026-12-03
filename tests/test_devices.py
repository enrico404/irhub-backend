import asyncio
import json
import threading

import httpx
import pytest

from app.adapters.drivers.broadlink import BroadlinkDriver
from app.adapters.drivers.catalog import classify_devtype
from app.adapters.drivers.fake import FakeDevice, FakeDriver
from app.adapters.storage import Database
from app.domain.errors import (
    DeviceAlreadyExists,
    DeviceLocked,
    DeviceNotFound,
    DeviceUnreachable,
    DeviceUnsupported,
    LearnTimeout,
    ValidationError,
    WifiProvisioningDisabled,
)
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.runtime import EventHub
from app.services.devices import DeviceService
from app.services.drivers import create_driver

RM4 = FakeDevice(
    ip="192.168.1.20",
    mac="aa:bb:cc:dd:ee:ff",
    devtype=0x51DA,
    name="RM4",
)
LOCKED = FakeDevice(
    ip="192.168.1.21",
    mac="11:22:33:44:55:66",
    devtype=0x2737,
    name="RM3",
    locked=True,
)


def test_catalog_recognizes_supported_minis_and_rejects_other_products() -> None:
    assert classify_devtype(0x2737) == "rm3_mini"
    assert classify_devtype(0x5F36) == "rm3_mini"
    assert classify_devtype(0x51DA) == "rm4_mini"
    assert classify_devtype(0x520D) == "rm4_mini"
    assert classify_devtype(0x520B) == "unsupported"
    assert classify_devtype(0x9999) == "unknown"


def test_fake_driver_discover_hello_connect_and_ping() -> None:
    driver = FakeDriver([RM4, LOCKED])

    found = driver.discover(timeout=1)
    assert [item.mac for item in found] == [RM4.mac, LOCKED.mac]
    assert found[0].model == "rm4_mini"
    assert found[1].locked is True

    hello = driver.hello(RM4.ip)
    assert hello.model == "rm4_mini"
    driver.connect(hello.mac)
    driver.ping(hello.mac)

    with pytest.raises(DeviceLocked):
        driver.connect(LOCKED.mac)


def test_fake_driver_reports_an_unknown_address_as_unreachable() -> None:
    driver = FakeDriver([RM4])

    with pytest.raises(DeviceUnreachable) as caught:
        driver.hello("192.0.2.10")

    assert caught.value.translation_key == "errors.device.unreachable"


def test_provision_keeps_the_password_out_of_the_driver_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = FakeDriver([RM4])

    with caplog.at_level("DEBUG"):
        driver.provision_wifi("home", "super-secret", 3)

    assert driver.provision_calls == [("home", 3)]
    assert "super-secret" not in caplog.text


def test_create_driver_selects_fake_or_real() -> None:
    assert isinstance(create_driver("fake"), FakeDriver)
    assert isinstance(create_driver("real"), BroadlinkDriver)


def _service() -> tuple[DeviceService, Database, FakeDriver]:
    database = Database(":memory:")
    driver = FakeDriver([RM4, LOCKED])
    service = DeviceService(database=database, driver=driver)
    return service, database, driver


def test_add_device_authenticates_and_persists() -> None:
    service, database, _driver = _service()

    device = service.add_device(ip=RM4.ip, name="Soggiorno")

    assert device.model == "rm4_mini"
    assert device.auth_state == "authenticated"
    assert database.get_device(device.id) is not None
    database.close()


def test_add_locked_device_tells_the_user_to_unlock_the_official_app() -> None:
    service, database, _driver = _service()

    with pytest.raises(DeviceLocked) as caught:
        service.add_device(ip=LOCKED.ip, name="Bloccato")

    assert caught.value.translation_key == "errors.device.locked"
    database.close()


def test_refresh_marks_an_unreachable_device_offline() -> None:
    service, database, driver = _service()
    device = service.add_device(ip=RM4.ip, name="Soggiorno")
    driver.reachable.remove(RM4.mac)

    events = service.refresh()

    stored = database.get_device(device.id)
    assert stored is not None
    assert stored.auth_state == "failed"
    assert events[0]["type"] == "device.offline"
    database.close()


@pytest.fixture
async def api_client():
    database = Database(":memory:")
    driver = FakeDriver([RM4, LOCKED])
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret", "WIFI_PROVISIONING": "0"}),
        database=database,
        driver=driver,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        yield client
    database.close()


@pytest.mark.asyncio
async def test_device_wizard_over_http(api_client: httpx.AsyncClient) -> None:
    denied = await api_client.get("/api/devices", headers={"Authorization": "Bearer wrong"})
    assert denied.status_code == 401
    body = denied.json()
    assert body["translation_key"] == "errors.unauthorized"

    discovered = await api_client.post("/api/devices/discover", json={"timeout": 1})
    assert discovered.status_code == 200
    assert discovered.json()[0]["model"] == "rm4_mini"

    created = await api_client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    assert created.status_code == 201
    device_id = created.json()["id"]

    listed = await api_client.get("/api/devices")
    assert listed.status_code == 200
    assert listed.json()[0]["name"] == "Soggiorno"

    locked = await api_client.post("/api/devices", json={"ip": LOCKED.ip, "name": "Bloccato"})
    assert locked.status_code == 409
    assert locked.json()["translation_key"] == "errors.device.locked"

    renamed = await api_client.patch(f"/api/devices/{device_id}", json={"name": "Camera"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Camera"

    tested = await api_client.post(f"/api/devices/{device_id}/test")
    assert tested.status_code == 200
    assert tested.json()["online"] is True

    provisioning = await api_client.post(
        "/api/devices/provision-wifi",
        json={"ssid": "home", "password": "super-secret", "security": 3},
    )
    assert provisioning.status_code == 403
    assert "super-secret" not in json.dumps(provisioning.json())

    deleted = await api_client.delete(f"/api/devices/{device_id}")
    assert deleted.status_code == 204


def test_learn_and_send_round_trip_on_the_fake_driver() -> None:
    driver = FakeDriver([RM4])
    driver.connect(RM4.mac)

    with pytest.raises(LearnTimeout):
        driver.learn(RM4.mac, timeout=1)

    driver.learn_queue[RM4.mac] = [b"\x26\x00\x00\x00"]
    assert driver.learn(RM4.mac, timeout=1) == b"\x26\x00\x00\x00"
    driver.send(RM4.mac, b"\x26\x00")
    assert driver.sent == [(RM4.mac, b"\x26\x00")]


def test_refresh_marks_a_reachable_device_online() -> None:
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    service = DeviceService(
        database=database,
        driver=driver,
        events=EventHub(),
    )
    device = service.add_device(ip=RM4.ip, name="Soggiorno")

    events = service.refresh()

    stored = database.get_device(device.id)
    assert stored is not None
    assert stored.auth_state == "authenticated"
    assert stored.last_seen_at is not None
    assert events == []
    driver.reachable.remove(RM4.mac)
    assert service.refresh()[0]["type"] == "device.offline"
    driver.reachable.add(RM4.mac)
    assert service.refresh()[0]["type"] == "device.online"
    assert service.refresh() == []
    database.close()


def test_refresh_keeps_a_rename_and_marks_a_locked_device() -> None:
    database = Database(":memory:")

    class SlowPing(FakeDriver):
        def __init__(self) -> None:
            super().__init__([RM4])
            self.calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        def ping(self, mac: str) -> None:
            self.calls += 1
            if self.calls > 1:
                self.started.set()
                assert self.release.wait(2)
            super().ping(mac)

    driver = SlowPing()
    service = DeviceService(database=database, driver=driver)
    device = service.add_device(ip=RM4.ip, name="Soggiorno")
    worker = threading.Thread(target=service.refresh)
    worker.start()
    assert driver.started.wait(2)
    service.update_device(device.id, name="Camera")
    driver.release.set()
    worker.join(2)

    stored = database.get_device(device.id)
    assert stored is not None
    assert stored.name == "Camera"
    assert stored.auth_state == "authenticated"

    def locked(_mac: str) -> None:
        raise DeviceLocked()

    driver.ping = locked
    events = service.refresh()
    stored = database.get_device(device.id)
    assert stored is not None
    assert stored.auth_state == "locked"
    assert stored.name == "Camera"
    assert events[0]["type"] == "device.locked"
    database.close()


def test_an_invalid_address_never_reaches_the_driver() -> None:
    service, database, driver = _service()

    with pytest.raises(ValidationError):
        service.add_device(ip="not-an-ip", name="Rotto")

    assert driver.reachable == {RM4.mac, LOCKED.mac}
    database.close()


def test_a_second_row_with_the_same_mac_is_a_conflict() -> None:
    service, database, _driver = _service()
    service.add_device(ip=RM4.ip, name="Soggiorno")
    service._database.list_devices = lambda: []

    with pytest.raises(DeviceAlreadyExists):
        service.add_device(ip=RM4.ip, name="Copia")
    database.close()


def test_wifi_inputs_that_do_not_fit_the_packet_are_rejected() -> None:
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    service = DeviceService(database=database, driver=driver, wifi_provisioning=True)

    with pytest.raises(ValidationError):
        service.provision_wifi(ssid="home", password="x" * 36, security=3)
    with pytest.raises(ValidationError):
        service.provision_wifi(ssid="home", password="secret", security=9)

    assert driver.provision_calls == []
    database.close()


def test_prepare_rebuilds_a_saved_device_without_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Generated:
        host = ("192.168.1.20", 80)
        is_locked = False

        def auth(self) -> bool:
            return True

    def build(_devtype: int, _host: tuple[str, int], mac: str) -> Generated:
        seen.append(mac)
        bytes.fromhex(mac)
        return Generated()

    monkeypatch.setattr("broadlink.gendevice", build)
    monkeypatch.setattr("broadlink.ping", lambda *_args, **_kwargs: None)
    driver = BroadlinkDriver()

    driver.prepare("192.168.1.20", "aa:bb:cc:dd:ee:ff", 0x51DA)
    driver.ping("aa:bb:cc:dd:ee:ff")

    assert seen == ["aabbccddeeff"]


def test_broadlink_ping_skips_device_while_learning(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    class LearningDevice:
        host = ("192.168.1.20", 80)
        is_locked = False

        def auth(self) -> bool:
            calls.append("auth")
            return True

        def enter_learning(self) -> None:
            calls.append("enter_learning")
            entered.set()

        def check_data(self) -> bytes:
            release.wait(2)
            return b"\x26\x00\x00\x00"

    monkeypatch.setattr("broadlink.ping", lambda *_args, **_kwargs: calls.append("ping"))
    driver = BroadlinkDriver()
    driver._devices["aa:bb:cc:dd:ee:ff"] = LearningDevice()

    result: list[bytes] = []
    worker = threading.Thread(
        target=lambda: result.append(driver.learn("aa:bb:cc:dd:ee:ff", timeout=2))
    )
    worker.start()
    assert entered.wait(2)
    driver.ping("aa:bb:cc:dd:ee:ff")
    release.set()
    worker.join(2)

    assert result == [b"\x26\x00\x00\x00"]
    assert calls == ["enter_learning"]


def test_unsupported_and_duplicate_devices_are_rejected() -> None:
    plug = FakeDevice(ip="192.168.1.22", mac="01:02:03:04:05:06", devtype=0x520B, name="Pro")
    database = Database(":memory:")
    service = DeviceService(database=database, driver=FakeDriver([plug, RM4]))

    with pytest.raises(DeviceUnsupported):
        service.add_device(ip=plug.ip, name="Pro")

    service.add_device(ip=RM4.ip, name="Uno")
    with pytest.raises(DeviceAlreadyExists):
        service.add_device(ip=RM4.ip, name="Due")
    with pytest.raises(DeviceNotFound):
        service.update_device("missing", name="Nessuno")
    database.close()


def test_connection_test_reports_an_offline_device() -> None:
    service, database, driver = _service()
    device = service.add_device(ip=RM4.ip, name="Soggiorno")
    driver.reachable.remove(RM4.mac)

    assert service.test_connection(device.id) is False
    database.close()


def test_wifi_provisioning_runs_only_when_enabled() -> None:
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    disabled = DeviceService(database=database, driver=driver, wifi_provisioning=False)
    with pytest.raises(WifiProvisioningDisabled):
        disabled.provision_wifi(ssid="home", password="super-secret", security=3)
    assert driver.provision_calls == []

    enabled = DeviceService(database=database, driver=driver, wifi_provisioning=True)
    enabled.provision_wifi(ssid="home", password="super-secret", security=3)
    assert driver.provision_calls == [("home", 3)]
    database.close()


@pytest.mark.asyncio
async def test_health_stays_public_when_a_token_is_configured() -> None:
    database = Database(":memory:")
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret"}),
        database=database,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    database.close()


@pytest.mark.asyncio
async def test_websocket_forwards_device_events() -> None:
    database = Database(":memory:")
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret"}),
        database=database,
        driver=FakeDriver(),
    )
    incoming: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    outgoing: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async def receive() -> dict[str, object]:
        return await incoming.get()

    async def send(message: dict[str, object]) -> None:
        await outgoing.put(message)

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": "/api/ws",
        "raw_path": b"/api/ws",
        "query_string": b"token=local-secret",
        "headers": [],
        "client": ("127.0.0.1", 123),
        "server": ("127.0.0.1", 80),
        "subprotocols": [],
        "state": {},
    }
    task = asyncio.create_task(app(scope, receive, send))
    await incoming.put({"type": "websocket.connect"})
    assert (await outgoing.get())["type"] == "websocket.accept"
    app.state.events.publish({"type": "device.online", "device_id": "abc"})
    sent = await outgoing.get()
    assert json.loads(str(sent["text"])) == {"type": "device.online", "device_id": "abc"}
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    database.close()


@pytest.mark.asyncio
async def test_websocket_drops_the_subscriber_when_the_client_leaves() -> None:
    database = Database(":memory:")
    app = create_app(
        settings_from_mapping({}),
        database=database,
        driver=FakeDriver(),
    )
    incoming: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    outgoing: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async def receive() -> dict[str, object]:
        return await incoming.get()

    async def send(message: dict[str, object]) -> None:
        await outgoing.put(message)

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": "/api/ws",
        "raw_path": b"/api/ws",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 123),
        "server": ("127.0.0.1", 80),
        "subprotocols": [],
        "state": {},
    }
    task = asyncio.create_task(app(scope, receive, send))
    await incoming.put({"type": "websocket.connect"})
    assert (await outgoing.get())["type"] == "websocket.accept"
    await incoming.put({"type": "websocket.disconnect"})
    await asyncio.wait_for(task, timeout=1)
    assert app.state.events._subscribers == []
    database.close()


@pytest.mark.asyncio
async def test_discovery_rejects_a_non_finite_timeout(api_client: httpx.AsyncClient) -> None:
    response = await api_client.post(
        "/api/devices/discover",
        content='{"timeout": NaN}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
