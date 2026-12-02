import asyncio
from threading import Thread

import httpx
import pytest

from app.adapters.drivers.fake import FakeDevice, FakeDriver
from app.adapters.storage import Database
from app.domain.errors import (
    CodeNotFound,
    DeviceBusy,
    DeviceNotFound,
    DeviceUnreachable,
    ImportTooLarge,
    LearnCancelled,
    LearnTimeout,
    RemoteNotFound,
    ValidationError,
)
from app.domain.records import Code
from app.domain.settings import settings_from_mapping
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex
from app.main import create_app
from app.runtime import EventHub
from app.services.devices import DeviceService
from app.services.gate import DeviceGate
from app.services.remotes import ImportedCode, RemoteService

RM4 = FakeDevice(
    ip="192.168.1.20",
    mac="aa:bb:cc:dd:ee:ff",
    devtype=0x51DA,
    name="RM4",
)


def _packet() -> bytes:
    return encode_pulses([560, 1690])


def _world(
    events: EventHub | None = None,
) -> tuple[Database, FakeDriver, RemoteService, str, str]:
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    devices = DeviceService(database=database, driver=driver)
    device = devices.add_device(ip=RM4.ip, name="Soggiorno")
    service = RemoteService(database=database, driver=driver, gate=DeviceGate(), events=events)
    remote = service.add_remote(device.id, name="Clima", icon="ac")
    return database, driver, service, device.id, remote.id


def test_learn_stores_the_frame_and_publishes_the_capture() -> None:
    hub = EventHub()
    queue = hub.subscribe()
    database, driver, service, _device_id, remote_id = _world(hub)
    packet = _packet()
    driver.learn_queue[RM4.mac] = [packet]

    code = service.learn(remote_id, name="Accendi")

    assert code.frame_hex == frame_to_hex(packet)
    assert code.pulses_us == tuple(decode_pulses(packet))
    assert queue.get_nowait()["type"] == "learn.started"
    captured = queue.get_nowait()
    assert captured["type"] == "learn.captured"
    assert captured["code_id"] == code.id
    service.send_code(code.id)
    assert driver.sent == [(RM4.mac, packet)]
    database.close()


def test_learn_timeout_releases_the_device_for_a_later_send() -> None:
    database, driver, service, device_id, remote_id = _world()
    packet = _packet()

    with pytest.raises(LearnTimeout):
        service.learn(remote_id, name="Niente", timeout=1)

    assert service.list_codes(remote_id) == []
    service.send_raw(device_id, frame_to_hex(packet))
    assert driver.sent == [(RM4.mac, packet)]
    database.close()


def test_cancel_stops_learning_without_saving_a_code() -> None:
    database, driver, service, _device_id, remote_id = _world()
    driver.hold_learn.clear()
    box: dict[str, Exception] = {}

    def run() -> None:
        try:
            service.learn(remote_id, name="Attesa", timeout=2)
        except Exception as exc:
            box["error"] = exc

    worker = Thread(target=run)
    worker.start()
    assert driver.learn_started.wait(2)
    service.cancel_learn(remote_id)
    worker.join(2)

    assert isinstance(box["error"], LearnCancelled)
    assert service.list_codes(remote_id) == []
    database.close()


def test_send_is_rejected_while_the_device_is_learning() -> None:
    database, driver, service, device_id, remote_id = _world()
    packet = _packet()
    driver.learn_queue[RM4.mac] = [packet]
    driver.hold_learn.clear()
    box: dict[str, Code] = {}

    def run() -> None:
        box["code"] = service.learn(remote_id, name="Attesa", timeout=2)

    worker = Thread(target=run)
    worker.start()
    assert driver.learn_started.wait(2)
    with pytest.raises(DeviceBusy):
        service.send_raw(device_id, frame_to_hex(packet))
    driver.hold_learn.set()
    worker.join(2)

    assert worker.is_alive() is False
    assert box["code"].name == "Attesa"
    database.close()


def test_import_is_all_or_nothing_and_rejects_a_large_batch() -> None:
    database, _driver, service, _device_id, remote_id = _world()
    packet = frame_to_hex(_packet())

    with pytest.raises(ValidationError) as caught:
        service.import_codes(
            remote_id,
            [
                ImportedCode(name="Ok", frame_hex=packet),
                ImportedCode(name="Bad", frame_hex="zz"),
            ],
        )

    assert caught.value.translation_key == "errors.code.frame"
    assert service.export_codes(remote_id) == []
    imported = service.import_codes(
        remote_id,
        [ImportedCode(name="Ok", frame_hex=packet, label="caldo")],
    )
    assert imported[0].label == "caldo"
    assert service.export_codes(remote_id)[0].name == "Ok"

    with pytest.raises(ImportTooLarge):
        service.import_codes(
            remote_id,
            [ImportedCode(name=f"C{index}", frame_hex=packet) for index in range(201)],
        )
    database.close()


def test_missing_records_are_rejected_and_delete_removes_codes() -> None:
    database, driver, service, device_id, remote_id = _world()
    driver.learn_queue[RM4.mac] = [_packet()]
    code = service.learn(remote_id, name="Accendi")
    renamed = service.update_remote(remote_id, name="Camera")

    assert renamed.name == "Camera"
    assert service.list_remotes(device_id)[0].name == "Camera"
    service.delete_code(code.id)
    assert database.get_code(code.id) is None
    service.delete_remote(remote_id)

    assert database.get_code(code.id) is None
    with pytest.raises(RemoteNotFound):
        service.update_remote(remote_id, name="X")
    with pytest.raises(DeviceNotFound):
        service.add_remote("missing", name="X")
    with pytest.raises(CodeNotFound):
        service.delete_code(code.id)
    database.close()


def test_an_offline_device_cannot_send() -> None:
    database, driver, service, device_id, _remote_id = _world()
    driver.reachable.remove(RM4.mac)

    with pytest.raises(DeviceUnreachable):
        service.send_raw(device_id, frame_to_hex(_packet()))

    database.close()


@pytest.fixture
async def api_client():
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret"}),
        database=database,
        driver=driver,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        yield client, driver
    database.close()


@pytest.mark.asyncio
async def test_remote_wizard_over_http(
    api_client: tuple[httpx.AsyncClient, FakeDriver],
) -> None:
    client, driver = api_client
    packet = _packet()
    created = await client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    device_id = created.json()["id"]

    denied = await client.get(
        f"/api/devices/{device_id}/remotes",
        headers={"Authorization": "Bearer wrong"},
    )
    assert denied.status_code == 401

    remote = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Clima", "icon": "ac"},
    )
    assert remote.status_code == 201
    remote_id = remote.json()["id"]

    driver.learn_queue[RM4.mac] = [packet]
    learned = await client.post(f"/api/remotes/{remote_id}/learn", json={"name": "Accendi"})
    assert learned.status_code == 201
    assert learned.json()["frame_hex"] == frame_to_hex(packet)
    code_id = learned.json()["id"]

    sent = await client.post(f"/api/codes/{code_id}/send")
    assert sent.status_code == 204
    assert driver.sent == [(RM4.mac, packet)]

    exported = await client.get(f"/api/remotes/{remote_id}/export")
    assert exported.status_code == 200
    assert exported.json()[0]["name"] == "Accendi"

    raw = await client.post(
        f"/api/devices/{device_id}/send",
        json={"frame_hex": "zz"},
    )
    assert raw.status_code == 422
    assert raw.json()["translation_key"] == "errors.code.frame"

    removed = await client.delete(f"/api/remotes/{remote_id}")
    assert removed.status_code == 204
    assert (await client.get(f"/api/remotes/{remote_id}/codes")).status_code == 404


@pytest.mark.asyncio
async def test_http_cancel_and_busy_do_not_overlap(
    api_client: tuple[httpx.AsyncClient, FakeDriver],
) -> None:
    client, driver = api_client
    packet = _packet()
    created = await client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    device_id = created.json()["id"]
    remote = await client.post(f"/api/devices/{device_id}/remotes", json={"name": "Clima"})
    remote_id = remote.json()["id"]
    driver.learn_queue[RM4.mac] = [packet, packet]
    driver.hold_learn.clear()

    learning = asyncio.create_task(
        client.post(
            f"/api/remotes/{remote_id}/learn",
            json={"name": "Attesa", "timeout": 2},
        )
    )
    assert await asyncio.to_thread(driver.learn_started.wait, 2)
    busy = await client.post(
        f"/api/devices/{device_id}/send",
        json={"frame_hex": frame_to_hex(packet)},
    )
    assert busy.status_code == 409
    assert busy.json()["translation_key"] == "errors.device.busy"

    cancelled = await client.post(f"/api/remotes/{remote_id}/learn/cancel")
    assert cancelled.status_code == 204
    result = await learning
    assert result.status_code == 409
    assert result.json()["translation_key"] == "errors.learn.cancelled"
    driver.hold_learn.set()


def test_a_follow_me_frame_is_sent_through_the_device_gate() -> None:
    database, driver, service, device_id, _remote_id = _world()
    packet = _packet()

    service.send_frame(device_id, packet)

    assert driver.sent == [(RM4.mac, packet)]
    database.close()
