import asyncio
from datetime import UTC, datetime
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
    SensorNotFound,
    ValidationError,
)
from app.domain.records import Code, Codec, Device, FollowMeProfile, Sensor
from app.domain.settings import settings_from_mapping
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex
from app.main import create_app
from app.runtime import EventHub
from app.services.devices import DeviceService
from app.services.gate import DeviceGate
from app.services.midea import is_midea_active_frame, midea_bytes
from app.services.remotes import ImportedCode, RemoteService

RM4 = FakeDevice(
    ip="192.168.1.20",
    mac="aa:bb:cc:dd:ee:ff",
    devtype=0x51DA,
    name="RM4",
)


def _packet() -> bytes:
    return encode_pulses([560, 1690])


def _midea(temperature_c: int) -> bytes:
    """A Midea 0xB2 command in cool mode with the given target temperature."""
    nibble = {17: 0x0, 18: 0x1, 19: 0x3, 20: 0x2, 21: 0x6, 22: 0x7, 23: 0x5, 24: 0x4}
    middle = 0x3F | 0xC0
    temperature = (nibble[temperature_c] << 4) | 0x0C
    return _midea_frame(0xB2, middle, temperature)


def _midea_frame(lead: int, middle: int, tail: int) -> bytes:
    values = (lead, (~lead) & 0xFF, middle, (~middle) & 0xFF, tail, (~tail) & 0xFF)
    bits = [(value >> shift) & 1 for value in values for shift in range(7, -1, -1)]
    pulses: list[int] = []
    for copy in range(2):
        pulses.extend((4500, 4500))
        for bit in bits:
            pulses.extend((560, 1710) if bit else (560, 595))
        pulses.extend((560, 5490) if copy == 0 else (560, 109460))
    return encode_pulses(pulses)


def _world(
    events: EventHub | None = None,
) -> tuple[Database, FakeDriver, RemoteService, str, str]:
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    devices = DeviceService(database=database, driver=driver)
    device = devices.add_device(ip=RM4.ip, name="Soggiorno")
    database.add_sensor(Sensor(id="room", name="Stanza", adapter_type="manual", config={}))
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
    sent = queue.get_nowait()
    assert sent["type"] == "send.ok"
    assert sent["name"] == "Accendi"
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
    assert renamed.sensor_id is None
    assert renamed.target_c == 22
    with_sensor = service.update_remote(remote_id, sensor_id="room", target_c=24)
    assert with_sensor.sensor_id == "room"
    assert with_sensor.target_c == 24
    assert with_sensor.fan_level == "auto"
    fanned = service.update_remote(remote_id, fan_level="2")
    assert fanned.fan_level == "2"
    assert fanned.target_c == 24
    with pytest.raises(ValidationError):
        service.update_remote(remote_id, fan_level="9")
    cleared = service.update_remote(remote_id, clear_sensor=True)
    assert cleared.sensor_id is None
    assert cleared.fan_level == "2"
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
async def test_the_api_saves_the_fan_speed_and_rejects_an_unknown_one(
    api_client: tuple[httpx.AsyncClient, FakeDriver],
) -> None:
    client, _driver = api_client
    created = await client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    device_id = created.json()["id"]
    remote = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Clima", "icon": "climate"},
    )
    remote_id = remote.json()["id"]
    assert remote.json()["fan_level"] == "auto"

    for level in ("3", "auto"):
        patched = await client.patch(f"/api/remotes/{remote_id}", json={"fan_level": level})
        assert patched.status_code == 200
        assert patched.json()["fan_level"] == level
        listed = await client.get(f"/api/devices/{device_id}/remotes")
        assert listed.json()[0]["fan_level"] == level

    rejected = await client.patch(f"/api/remotes/{remote_id}", json={"fan_level": "9"})
    assert rejected.status_code == 422
    assert rejected.json()["translation_key"] == "errors.remote.fan"


@pytest.mark.asyncio
async def test_a_new_climate_remembers_midea_or_another_brand(
    api_client: tuple[httpx.AsyncClient, FakeDriver],
) -> None:
    client, _driver = api_client
    created = await client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    device_id = created.json()["id"]

    other = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Sala", "icon": "climate", "brand": "other"},
    )
    assert other.status_code == 201
    assert other.json()["brand"] == "other"
    listed = await client.get(f"/api/devices/{device_id}/remotes")
    assert listed.json()[0]["brand"] == "other"

    midea = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Camera", "icon": "climate"},
    )
    assert midea.json()["brand"] == "midea"

    rejected = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Bagno", "icon": "climate", "brand": "daikin"},
    )
    assert rejected.status_code == 422
    assert rejected.json()["translation_key"] == "errors.remote.brand"

    changed = await client.patch(f"/api/remotes/{other.json()['id']}", json={"brand": "midea"})
    assert changed.status_code == 200
    assert changed.json()["brand"] == "midea"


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


def test_a_routine_can_send_a_button_by_name() -> None:
    database, driver, service, _device_id, remote_id = _world()
    packet = _packet()
    first = service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(packet))]
    )

    service.send_code_by_name(remote_id, "power")
    service.send_code_by_name(remote_id, "power")

    assert driver.sent == [(RM4.mac, packet), (RM4.mac, packet)]
    with pytest.raises(CodeNotFound):
        service.send_code_by_name(remote_id, "missing")
    assert len(service.list_codes(remote_id)) == 1
    assert first[0].name == "power"
    database.close()


def test_a_routine_can_set_a_midea_temperature() -> None:
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )

    service.send_midea_temperature(remote_id, 24)

    assert len(driver.sent) == 1
    values = midea_bytes(driver.sent[0][1])
    assert values is not None
    assert values[4] >> 4 == 0x4
    assert is_midea_active_frame(driver.sent[0][1]) is True
    with pytest.raises(ValidationError):
        service.send_midea_temperature(remote_id, 31)
    database.close()


def test_changing_the_fan_speed_does_not_rearm_follow_me() -> None:
    """Auto is an active frame, but it is not a power on: Follow Me stays silent."""
    database, driver, service, _device_id, remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    auto = _midea_frame(0xB2, 0xBF, 0x6C)
    service.import_codes(remote_id, [ImportedCode(name="fan-auto", frame_hex=frame_to_hex(auto))])

    service.send_code_by_name(remote_id, "fan-auto")

    assert len(driver.sent) == 1
    sent = midea_bytes(driver.sent[0][1])
    assert sent is not None
    # Auto is the speed the button asks for; the degrees follow the saved target instead
    # of the one baked into the learned frame.
    assert (sent[2] & 0xF0) >> 4 == 0xB
    assert sent[4] >> 4 == 0x7  # 22, the remote's default target
    assert rearmed == []
    database.close()


def test_the_swing_button_does_not_rearm_follow_me() -> None:
    """Swing only moves the vane. It must not restart Follow Me with its beep."""
    database, driver, service, _device_id, remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    swing = _midea(22)
    service.import_codes(remote_id, [ImportedCode(name="swing", frame_hex=frame_to_hex(swing))])

    service.send_code_by_name(remote_id, "swing")

    assert driver.sent == [(RM4.mac, swing)]
    assert rearmed == []
    database.close()


def test_the_off_button_pauses_follow_me_until_power_on() -> None:
    """Spegnimento from a routine or the climate pad must not keep sending Follow Me."""
    database, driver, service, _device_id, remote_id = _world()
    paused: list[str] = []
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    service.set_on_power_off(paused.append)
    frame = frame_to_hex(_midea(22))
    imported = service.import_codes(
        remote_id,
        [
            ImportedCode(name="off", frame_hex=frame),
            ImportedCode(name="power", frame_hex=frame),
        ],
    )

    service.send_code(imported[0].id)
    service.send_code_by_name(remote_id, "off")
    assert paused == [remote_id, remote_id]
    assert rearmed == []

    service.send_code_by_name(remote_id, "power")
    assert rearmed == [remote_id]
    assert len(driver.sent) == 3
    database.close()


def test_deleting_a_climate_removes_its_follow_me_only() -> None:
    database, _driver, service, device_id, camera_id = _world()
    database.add_sensor(Sensor(id="sala", name="Sala", adapter_type="manual", config={}))
    sala = service.add_remote(device_id, name="Sala", icon="climate")
    service.update_remote(sala.id, sensor_id="sala")
    database.add_codec(
        Codec(id="codec-1", name="Midea", type="protocol", config={"protocol": "midea_follow_me"})
    )
    database.add_profile(
        FollowMeProfile(
            id="follow-camera",
            name="Segui Camera",
            device_id=device_id,
            sensor_id="room",
            codec_id="codec-1",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="live",
            enabled=True,
            fallback_code_id=None,
            remote_id=camera_id,
        )
    )
    database.add_profile(
        FollowMeProfile(
            id="follow-sala",
            name="Segui Sala",
            device_id=device_id,
            sensor_id="sala",
            codec_id="codec-1",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="live",
            enabled=False,
            fallback_code_id=None,
            remote_id=sala.id,
        )
    )

    service.delete_remote(camera_id)

    assert database.get_remote(camera_id) is None
    assert database.get_profile("follow-camera") is None
    assert database.get_profile("follow-sala") is not None
    assert database.get_profile("follow-sala").remote_id == sala.id
    database.close()


def test_the_power_button_still_rearms_follow_me() -> None:
    database, driver, service, _device_id, remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    power = _midea(22)
    service.import_codes(remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(power))])

    service.send_code_by_name(remote_id, "power")

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    # The screen still has its defaults: 22 degrees and fan auto, not the learned fan nibble.
    assert values[4] >> 4 == 0x7
    assert (values[2] & 0xF0) >> 4 == 0xB
    assert len(rearmed) == 1
    database.close()


def test_the_power_button_sends_the_saved_climate_not_the_learned_snapshot() -> None:
    """The bug: power was learned at 21, so turning the AC on ignored 20 degrees and fan 3."""
    database, driver, service, _device_id, remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    # Captured while the physical remote showed 21 degrees and fan 1.
    learned = _midea_frame(0xB2, 0x9F, 0x6C)
    service.import_codes(remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(learned))])
    service.update_remote(remote_id, target_c=20, fan_level="3")

    service.send_code_by_name(remote_id, "power")

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    assert (values[2] & 0x0F) == 0x0F  # still a power-on frame
    assert (values[2] & 0xF0) >> 4 == 0x3  # fan 3, not the learned fan 1
    assert values[3] == (~values[2]) & 0xFF
    assert values[4] >> 4 == 0x2  # 20 degrees, not the learned 21
    assert (values[4] & 0x0F) == 0x0C  # the learned mode stays
    assert values[5] == (~values[4]) & 0xFF
    remembered = service.update_remote(remote_id, target_c=None)
    assert remembered.target_c == 20
    assert remembered.fan_level == "3"
    assert remembered.power == "on"
    assert rearmed == [remote_id]
    database.close()


def test_another_brand_sends_the_learned_power_command_whole() -> None:
    """Without a known bit layout, power must leave as it was learned, even at 21 degrees."""
    database, driver, service, device_id, _remote_id = _world()
    remote = service.add_remote(device_id, name="Altro", icon="climate", brand="other")
    learned = _midea_frame(0xB2, 0x9F, 0x6C)
    service.import_codes(remote.id, [ImportedCode(name="power", frame_hex=frame_to_hex(learned))])
    service.import_codes(
        remote.id,
        [
            ImportedCode(
                name="fan-3",
                frame_hex=frame_to_hex(_midea_frame(0xB2, 0x3F, 0x6C)),
            )
        ],
    )
    service.update_remote(remote.id, target_c=20, fan_level="3")

    service.send_code_by_name(remote.id, "power")
    service.send_code_by_name(remote.id, "fan-3")

    assert driver.sent[0][1] == learned
    assert driver.sent[1][1] == _midea_frame(0xB2, 0x3F, 0x6C)
    copied = service.clone_remote(remote.id, name="Copia", device_id=device_id, sensor_id="room")
    assert copied.remote.brand == "other"
    with pytest.raises(ValidationError) as caught:
        service.send_midea_temperature(remote.id, 20)
    assert caught.value.translation_key == "errors.routine.no_midea"
    assert len(driver.sent) == 2
    database.close()


def test_setting_a_temperature_keeps_follow_me_silent() -> None:
    """The display arrows must not restart Follow Me with its beep."""
    database, driver, service, _device_id, remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )

    service.send_midea_temperature(remote_id, 24)

    assert len(driver.sent) == 1
    assert rearmed == []
    assert service.update_remote(remote_id).power == "on"
    database.close()


def test_the_climate_remembers_on_and_off() -> None:
    database, _driver, service, device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22))),
            ImportedCode(name="off", frame_hex=frame_to_hex(_midea(22))),
            ImportedCode(name="swing", frame_hex=frame_to_hex(_midea(22))),
        ],
    )
    assert service.update_remote(remote_id).power == "unknown"

    service.send_code_by_name(remote_id, "off")
    assert service.update_remote(remote_id).power == "off"
    service.send_midea_temperature(remote_id, 20)
    assert service.update_remote(remote_id).power == "on"
    service.send_code_by_name(remote_id, "swing")
    assert service.update_remote(remote_id).power == "on"
    service.send_code_by_name(remote_id, "off")
    assert service.update_remote(remote_id).power == "off"
    service.send_raw(device_id, frame_to_hex(_midea(21)), remote_id=remote_id, name="clima 21")
    remembered = service.update_remote(remote_id)
    assert remembered.power == "on"
    assert remembered.target_c == 22
    database.close()


def test_a_degree_up_moves_from_the_current_target_not_from_the_learned_button() -> None:
    """The bug: a learned "up" was captured at 23, so "one degree up" from 21 sent 23."""
    database, driver, service, _device_id, remote_id = _world()
    # The learned buttons carry the temperature of the moment they were captured.
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="up", frame_hex=frame_to_hex(_midea(23))),
            ImportedCode(name="down", frame_hex=frame_to_hex(_midea(23))),
        ],
    )
    service.update_remote(remote_id, target_c=21)

    assert service.step_midea_temperature(remote_id, 1) == 22

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    assert values[4] >> 4 == 0x7  # 22 degrees
    # The new target is remembered, so the next step starts from there.
    assert service.update_remote(remote_id, target_c=None).target_c == 22
    database.close()


def test_a_degree_down_from_the_saved_target_and_the_edges_hold() -> None:
    database, _driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )
    service.update_remote(remote_id, target_c=18)

    assert service.step_midea_temperature(remote_id, -1) == 17
    # Below the lowest temperature the air conditioner knows, it stays at 17.
    assert service.step_midea_temperature(remote_id, -1) == 17
    database.close()


def test_a_degree_step_never_goes_above_the_highest_temperature() -> None:
    database, _driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )
    service.update_remote(remote_id, target_c=30)

    assert service.step_midea_temperature(remote_id, 1) == 30
    database.close()


def test_a_leap_from_the_frame_starting_point_is_not_the_learned_button() -> None:
    """From a target of 21, a step goes to 22; the learned 23 must not be sent."""
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [ImportedCode(name="up", frame_hex=frame_to_hex(_midea(23)))],
    )
    service.update_remote(remote_id, target_c=21)

    service.step_midea_temperature(remote_id, 1)

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    assert values[4] >> 4 == 0x7  # 22 degrees, not the 0x5 of the learned 23
    database.close()


def test_a_routine_keeps_the_saved_fan_speed_not_the_newest_learned_button() -> None:
    """The bug: fan-auto was learned last, so every routine turned the AC on at auto."""
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="power", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x3F, 0x6C))),
            ImportedCode(name="fan-3", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x3F, 0x6C))),
            ImportedCode(name="fan-auto", frame_hex=frame_to_hex(_midea_frame(0xB2, 0xBF, 0x6C))),
        ],
    )
    # The user set fan 3: that is the speed the routine must send.
    service.update_remote(remote_id, target_c=21, fan_level="3")

    service.send_midea_temperature(remote_id, 21)

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    assert (values[2] & 0xF0) >> 4 == 0x3  # fan 3, not the learned auto (0xB)
    assert values[3] == (~values[2]) & 0xFF
    database.close()


def test_every_saved_fan_speed_reaches_the_frame() -> None:
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )

    for level, nibble in (("1", 0x9), ("2", 0x5), ("3", 0x3), ("auto", 0xB)):
        service.update_remote(remote_id, fan_level=level)
        service.send_midea_temperature(remote_id, 22)
        values = midea_bytes(driver.sent[-1][1])
        assert values is not None
        assert (values[2] & 0xF0) >> 4 == nibble, level
    database.close()


def test_a_learned_fan_button_keeps_the_temperature_where_it_is() -> None:
    """The bug: fan buttons were captured at 21, so pressing one moved 25 back to 21."""
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22))),
            # Captured while the AC was at 21, like the real remote.
            ImportedCode(name="fan-2", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x5F, 0x6C))),
        ],
    )
    service.update_remote(remote_id, target_c=25)

    service.send_code_by_name(remote_id, "fan-2")

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    assert (values[2] & 0xF0) >> 4 == 0x5  # fan 2, from the learned button
    assert values[4] >> 4 == 0xC  # 25 degrees, not the 21 baked into the button
    assert values[5] == (~values[4]) & 0xFF
    database.close()


def test_a_fan_button_leaves_the_saved_target_alone() -> None:
    database, _driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [ImportedCode(name="fan-1", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x9F, 0x6C)))],
    )
    service.update_remote(remote_id, target_c=24)

    service.send_code_by_name(remote_id, "fan-1")

    assert service.update_remote(remote_id, target_c=None).target_c == 24
    database.close()


def test_a_fan_button_saves_the_speed_it_sent() -> None:
    """Pressing fan 2 in Clima must leave the screen showing 2, not the old level."""
    database, _driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="fan-1", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x9F, 0x6C))),
            ImportedCode(name="fan-2", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x5F, 0x6C))),
            ImportedCode(name="fan-auto", frame_hex=frame_to_hex(_midea_frame(0xB2, 0xBF, 0x6C))),
        ],
    )
    service.update_remote(remote_id, fan_level="1")

    service.send_code_by_name(remote_id, "fan-2")
    assert service.update_remote(remote_id, target_c=None).fan_level == "2"

    service.send_code_by_name(remote_id, "fan-auto")
    assert service.update_remote(remote_id, target_c=None).fan_level == "auto"
    database.close()


def test_a_temperature_button_still_does_not_rewrite_the_fan_speed() -> None:
    """A learned "up" keeps its own frame: it is not a fan button and must not be touched."""
    database, driver, service, _device_id, remote_id = _world()
    service.import_codes(
        remote_id,
        [ImportedCode(name="up", frame_hex=frame_to_hex(_midea_frame(0xB2, 0x9F, 0x7C)))],
    )
    service.update_remote(remote_id, target_c=25, fan_level="3")

    service.send_code_by_name(remote_id, "up")

    values = midea_bytes(driver.sent[-1][1])
    assert values is not None
    # The learned frame goes out as captured: fan 1 at 22 degrees, and the target follows.
    assert (values[2] & 0xF0) >> 4 == 0x9
    assert values[4] >> 4 == 0x7
    assert service.update_remote(remote_id, target_c=None).target_c == 22
    database.close()


def test_a_raw_frame_keeps_follow_me_silent() -> None:
    database, driver, service, device_id, _remote_id = _world()
    rearmed: list[str] = []
    service.set_on_power(rearmed.append)

    service.send_raw(device_id, frame_to_hex(_midea(23)))

    assert len(driver.sent) == 1
    assert rearmed == []
    database.close()


def test_clone_copies_codes_and_a_disabled_follow_me_onto_the_chosen_device() -> None:
    database, _driver, service, device_id, remote_id = _world()
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    packet = _packet()
    database.add_code(
        Code(
            id="power",
            remote_id=remote_id,
            name="power",
            frame_hex=frame_to_hex(packet),
            pulses_us=tuple(decode_pulses(packet)),
            label="on",
            created_at=now,
        )
    )
    service.update_remote(remote_id, sensor_id="room", target_c=24, fan_level="2")
    database.add_sensor(Sensor(id="camera", name="Camera", adapter_type="manual", config={}))
    database.add_device(
        Device(
            id="other-device",
            name="Camera RM",
            ip="192.168.1.30",
            mac="11:22:33:44:55:66",
            model="rm4_mini",
            devtype=0x51DA,
            auth_state="authenticated",
            last_seen_at=None,
            created_at=now,
        )
    )
    database.add_codec(
        Codec(id="codec-1", name="Midea", type="protocol", config={"protocol": "midea_follow_me"})
    )
    database.add_profile(
        FollowMeProfile(
            id="follow-1",
            name="Segui Clima",
            device_id=device_id,
            sensor_id="room",
            codec_id="codec-1",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id="power",
            mode="live",
            enabled=True,
            fallback_code_id=None,
        )
    )

    cloned = service.clone_remote(
        remote_id,
        name="Clima camera",
        device_id="other-device",
        sensor_id="camera",
    )

    assert cloned.remote.device_id == "other-device"
    assert cloned.remote.name == "Clima camera"
    assert cloned.remote.sensor_id == "camera"
    assert cloned.remote.target_c == 24
    assert cloned.remote.fan_level == "2"
    assert cloned.remote.icon == "ac"
    copies = service.list_codes(cloned.remote.id)
    assert [(code.name, code.frame_hex, code.label) for code in copies] == [
        ("power", frame_to_hex(packet), "on")
    ]
    assert copies[0].id != "power"
    assert service.list_codes(remote_id)[0].id == "power"
    assert database.get_remote(remote_id).sensor_id == "room"
    profile = database.get_profile(cloned.follow_profile_id or "")
    assert profile is not None
    assert profile.enabled is False
    assert profile.device_id == "other-device"
    assert profile.sensor_id == "camera"
    assert profile.codec_id == "codec-1"
    assert profile.activation_code_id == copies[0].id
    assert profile.mode == "live"
    assert profile.interval_seconds == 180
    assert profile.name == "Segui Clima camera"
    assert database.get_profile("follow-1").enabled is True
    database.close()


def test_clone_without_follow_me_still_copies_the_codes() -> None:
    database, _driver, service, device_id, remote_id = _world()
    packet = _packet()
    service.import_codes(remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(packet))])

    cloned = service.clone_remote(
        remote_id,
        name="Copia",
        device_id=device_id,
        sensor_id="room",
    )

    assert cloned.follow_profile_id is None
    assert [code.name for code in service.list_codes(cloned.remote.id)] == ["power"]
    assert len(service.list_codes(remote_id)) == 1
    database.close()


def test_clone_refuses_a_missing_sensor_without_creating_a_remote() -> None:
    database, _driver, service, device_id, remote_id = _world()

    with pytest.raises(SensorNotFound):
        service.clone_remote(
            remote_id,
            name="Copia",
            device_id=device_id,
            sensor_id="missing",
        )

    assert [item.id for item in service.list_remotes(device_id)] == [remote_id]
    database.close()


def test_clone_refuses_a_blank_name_without_creating_a_remote() -> None:
    database, _driver, service, device_id, remote_id = _world()

    with pytest.raises(ValidationError) as error:
        service.clone_remote(remote_id, name="  ", device_id=device_id, sensor_id="room")

    assert error.value.translation_key == "errors.remote.name"
    assert [item.id for item in service.list_remotes(device_id)] == [remote_id]
    database.close()


@pytest.mark.asyncio
async def test_the_clone_endpoint_copies_the_climate(
    api_client: tuple[httpx.AsyncClient, FakeDriver],
) -> None:
    client, driver = api_client
    packet = _packet()
    created = await client.post("/api/devices", json={"ip": RM4.ip, "name": "Soggiorno"})
    device_id = created.json()["id"]
    sensor = await client.post(
        "/api/sensors",
        json={"name": "Stanza", "adapter_type": "manual", "config": {}},
    )
    sensor_id = sensor.json()["id"]
    remote = await client.post(
        f"/api/devices/{device_id}/remotes",
        json={"name": "Clima", "icon": "climate"},
    )
    remote_id = remote.json()["id"]
    patched = await client.patch(
        f"/api/remotes/{remote_id}",
        json={"sensor_id": sensor_id, "target_c": 21, "fan_level": "1"},
    )
    assert patched.status_code == 200
    driver.learn_queue[RM4.mac] = [packet]
    learned = await client.post(f"/api/remotes/{remote_id}/learn", json={"name": "Accendi"})
    assert learned.status_code == 201

    cloned = await client.post(
        f"/api/remotes/{remote_id}/clone",
        json={"name": "Copia", "device_id": device_id, "sensor_id": sensor_id},
    )

    assert cloned.status_code == 201
    body = cloned.json()
    assert body["id"] != remote_id
    assert body["name"] == "Copia"
    assert body["target_c"] == 21
    assert body["fan_level"] == "1"
    assert body["sensor_id"] == sensor_id
    assert body["follow_profile_id"] is None
    codes = await client.get(f"/api/remotes/{body['id']}/codes")
    assert codes.status_code == 200
    assert codes.json()[0]["name"] == "Accendi"
    assert codes.json()[0]["frame_hex"] == frame_to_hex(packet)
    assert codes.json()[0]["id"] != learned.json()["id"]
    original = await client.get(f"/api/remotes/{remote_id}/codes")
    assert len(original.json()) == 1
    missing = await client.post(
        f"/api/remotes/{remote_id}/clone",
        json={"name": "Copia", "device_id": device_id, "sensor_id": "missing"},
    )
    assert missing.status_code == 404


def test_a_temperature_arrow_names_the_climate_in_the_log() -> None:
    hub = EventHub()
    queue = hub.subscribe()
    database, driver, service, device_id, remote_id = _world(hub)
    packet = _packet()

    service.send_raw(device_id, frame_to_hex(packet), remote_id=remote_id, name="clima 24")

    sent = queue.get_nowait()
    assert sent["type"] == "send.ok"
    assert sent["device_id"] == device_id
    assert sent["remote_id"] == remote_id
    assert sent["name"] == "clima 24"
    assert driver.sent == [(RM4.mac, packet)]
    database.close()
