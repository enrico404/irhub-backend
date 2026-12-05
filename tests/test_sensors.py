import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from app.adapters.sensors.http import UrllibJsonClient
from app.adapters.storage import Database
from app.domain.clock import Clock
from app.domain.errors import (
    SensorAdapterUnavailable,
    SensorNotFound,
    SensorPollFailed,
    ValidationError,
)
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.runtime import EventHub
from app.services.sensors import SensorService


class FrozenClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


class FakeHttp:
    def __init__(
        self,
        body: Mapping[str, object] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.body = {} if body is None else body
        self.error = error
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get_json(self, url: str, headers: Mapping[str, str]) -> Mapping[str, object]:
        self.calls.append((url, dict(headers)))
        if self.error is not None:
            raise self.error
        return self.body


def _service(
    http: FakeHttp | None = None,
    *,
    clock: Clock | None = None,
    events: EventHub | None = None,
) -> tuple[Database, FakeHttp, SensorService]:
    database = Database(":memory:")
    client = http if http is not None else FakeHttp()
    service = SensorService(
        database=database,
        http=client,
        retention_days=30,
        clock=clock,
        events=events,
    )
    return database, client, service


def test_a_sensor_can_be_renamed() -> None:
    database, _client, service = _service()
    sensor = service.add_sensor(name="Stanza", adapter_type="manual")

    renamed = service.update_sensor(sensor.id, name="  Camera  ")

    assert renamed.name == "Camera"
    assert renamed.adapter_type == "manual"
    assert service.list_sensors()[0].name == "Camera"
    with pytest.raises(ValidationError) as empty:
        service.update_sensor(sensor.id, name="   ")
    assert empty.value.translation_key == "errors.sensor.name"
    with pytest.raises(SensorNotFound):
        service.update_sensor("missing", name="Nessuno")
    database.close()


def test_push_and_manual_readings_are_kept_for_one_day() -> None:
    now = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    clock = FrozenClock(now - timedelta(days=31))
    hub = EventHub()
    queue = hub.subscribe()
    database, _client, service = _service(clock=clock, events=hub)
    push = service.add_sensor(name="Stanza", adapter_type="push")
    manual = service.add_sensor(name="Manuale", adapter_type="manual")

    service.record(push.id, temperature_c=18.0)
    clock.moment = now - timedelta(hours=1)
    recent = service.record(push.id, temperature_c=21.5, humidity_pct=40)
    service.record(manual.id, temperature_c=22)

    clock.moment = now
    window = service.readings(push.id, hours=24)
    assert [item.temperature_c for item in window] == [21.5]
    assert recent.humidity_pct == 40
    assert queue.get_nowait()["type"] == "sensor.reading"
    assert service.purge() == 1
    assert [item.temperature_c for item in service.readings(push.id, hours=24 * 40)] == [21.5]
    assert len(service.list_sensors()) == 2

    service.delete_sensor(push.id)
    since = datetime(2000, 1, 1, tzinfo=UTC)
    assert database.list_readings(push.id, since=since) == []
    with pytest.raises(SensorNotFound):
        service.record(push.id, temperature_c=1)
    database.close()


def test_a_small_temperature_change_still_notifies_the_frontend() -> None:
    """19.7 to 19.9 is a real change: the screen must be told to reload."""
    clock = FrozenClock(datetime(2026, 12, 2, 8, 0, tzinfo=UTC))
    hub = EventHub()
    queue = hub.subscribe()
    database, _client, service = _service(clock=clock, events=hub)
    sensor = service.add_sensor(name="Sala", adapter_type="push")

    service.record(sensor.id, temperature_c=19.7)
    clock.moment = clock.moment + timedelta(minutes=1)
    service.record(sensor.id, temperature_c=19.9)

    assert queue.get_nowait()["type"] == "sensor.reading"
    second = queue.get_nowait()
    assert second["type"] == "sensor.reading"
    assert second["temperature_c"] == pytest.approx(19.9)
    database.close()


def test_http_poll_reads_configured_fields_and_rejects_unsafe_urls() -> None:
    http = FakeHttp(
        {"temp_c": 19.25, "rh": 55},
    )
    database, client, service = _service(http)
    sensor = service.add_sensor(
        name="HTTP",
        adapter_type="http_json",
        config={
            "url": "http://sensor.local/status",
            "temperature_key": "temp_c",
            "humidity_key": "rh",
            "headers": {"Authorization": "Bearer sensor-token"},
        },
    )

    reading = service.poll(sensor.id)

    assert reading.temperature_c == 19.25
    assert reading.humidity_pct == 55
    assert client.calls == [
        ("http://sensor.local/status", {"Authorization": "Bearer sensor-token"})
    ]
    with pytest.raises(ValidationError) as pushed:
        service.record(sensor.id, temperature_c=1)
    assert pushed.value.translation_key == "errors.sensor.push"
    with pytest.raises(ValidationError) as local:
        service.poll(
            service.add_sensor(
                name="File",
                adapter_type="http_json",
                config={"url": "file:///etc/passwd"},
            ).id
        )
    assert local.value.translation_key == "errors.sensor.url"
    assert len(client.calls) == 1

    client.body = {}
    empty = service.add_sensor(
        name="Vuoto",
        adapter_type="http_json",
        config={"url": "https://sensor.local/status"},
    )
    with pytest.raises(ValidationError) as missing:
        service.poll(empty.id)
    assert missing.value.translation_key == "errors.sensor.field"

    client.body = {"temperature": True}
    with pytest.raises(ValidationError):
        service.poll(empty.id)

    numbered = service.add_sensor(
        name="Chiave",
        adapter_type="http_json",
        config={"url": "http://sensor.local/status", "temperature_key": 5},
    )
    with pytest.raises(ValidationError):
        service.poll(numbered.id)

    blank = service.add_sensor(name="Vuoto URL", adapter_type="http_json", config={"url": "  "})
    with pytest.raises(ValidationError):
        service.poll(blank.id)

    client.body = {"temp_c": 20}
    partial = service.add_sensor(
        name="Parziale",
        adapter_type="http_json",
        config={
            "url": "http://sensor.local/status",
            "temperature_key": "temp_c",
            "humidity_key": "rh",
        },
    )
    assert service.poll(partial.id).humidity_pct is None

    for headers in ({"X": 1}, {1: "a"}):
        badly_typed = service.add_sensor(
            name="Header",
            adapter_type="http_json",
            config={"url": "http://sensor.local/status", "headers": headers},
        )
        with pytest.raises(ValidationError):
            service.poll(badly_typed.id)
    database.close()


def test_poll_failures_and_bluetooth_stay_explicit() -> None:
    http = FakeHttp(error=SensorPollFailed())
    database, _client, service = _service(http)
    broken = service.add_sensor(
        name="Rotto",
        adapter_type="http_json",
        config={"url": "https://sensor.local/status"},
    )
    push = service.add_sensor(name="Push", adapter_type="push")
    ble = service.add_sensor(name="BLE", adapter_type="ble")
    missing_field = service.add_sensor(
        name="Campo",
        adapter_type="http_json",
        config={"url": "http://sensor.local/status", "headers": "nope"},
    )

    with pytest.raises(SensorPollFailed):
        service.poll(broken.id)
    with pytest.raises(ValidationError) as polled:
        service.poll(push.id)
    assert polled.value.translation_key == "errors.sensor.poll"
    with pytest.raises(SensorAdapterUnavailable):
        service.poll(ble.id)
    with pytest.raises(SensorAdapterUnavailable):
        service.record(ble.id, temperature_c=1)
    with pytest.raises(ValidationError) as headers:
        service.poll(missing_field.id)
    assert headers.value.translation_key == "errors.sensor.headers"
    database.close()


def test_urllib_client_reads_json_and_reports_a_closed_port() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/list":
                body = b"[]"
            elif self.path == "/bad":
                body = b"not-json"
            elif self.headers.get("Authorization") != "Bearer sensor-token":
                self.send_response(401)
                self.end_headers()
                return
            else:
                body = json.dumps({"temperature": 21.5}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    port = server.server_address[1]
    try:
        payload = UrllibJsonClient().get_json(
            f"http://127.0.0.1:{port}/status",
            {"Authorization": "Bearer sensor-token"},
        )
        assert payload["temperature"] == 21.5
        with pytest.raises(SensorPollFailed):
            UrllibJsonClient().get_json(f"http://127.0.0.1:{port}/status", {})
        with pytest.raises(SensorPollFailed):
            UrllibJsonClient().get_json(
                f"http://127.0.0.1:{port}/list",
                {"Authorization": "Bearer sensor-token"},
            )
        with pytest.raises(SensorPollFailed):
            UrllibJsonClient().get_json(
                f"http://127.0.0.1:{port}/bad",
                {"Authorization": "Bearer sensor-token"},
            )
    finally:
        server.shutdown()
        thread.join()

    with pytest.raises(SensorPollFailed):
        UrllibJsonClient(timeout=0.2).get_json("http://127.0.0.1:1/missing", {})


@pytest.fixture
async def api_client():
    database = Database(":memory:")
    app = create_app(
        settings_from_mapping({"ACCESS_TOKEN": "local-secret"}),
        database=database,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        yield client
    database.close()


@pytest.mark.asyncio
async def test_sensor_push_over_http(api_client: httpx.AsyncClient) -> None:
    denied = await api_client.get("/api/sensors", headers={"Authorization": "Bearer no"})
    assert denied.status_code == 401

    created = await api_client.post(
        "/api/sensors",
        json={"name": "Stanza", "adapter_type": "push"},
    )
    assert created.status_code == 201
    sensor_id = created.json()["id"]
    assert created.json()["temperature_c"] is None

    stored = await api_client.post(
        f"/api/sensors/{sensor_id}/readings",
        json={"temperature_c": 21.5, "humidity_pct": 40},
    )
    assert stored.status_code == 201

    listed = await api_client.get(f"/api/sensors/{sensor_id}/readings")
    assert listed.status_code == 200
    assert listed.json()[0]["temperature_c"] == 21.5

    sensors = await api_client.get("/api/sensors")
    saved = next(item for item in sensors.json() if item["id"] == sensor_id)
    assert saved["temperature_c"] == 21.5

    ble = await api_client.post("/api/sensors", json={"name": "BLE", "adapter_type": "ble"})
    refused = await api_client.post(
        f"/api/sensors/{ble.json()['id']}/readings",
        json={"temperature_c": 1},
    )
    assert refused.status_code == 501
    assert refused.json()["translation_key"] == "errors.sensor.ble"


@pytest.mark.asyncio
async def test_sensor_rename_over_http(api_client: httpx.AsyncClient) -> None:
    created = await api_client.post(
        "/api/sensors",
        json={"name": "Stanza", "adapter_type": "manual"},
    )
    sensor_id = created.json()["id"]

    renamed = await api_client.patch(f"/api/sensors/{sensor_id}", json={"name": "Camera"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Camera"
    assert renamed.json()["adapter_type"] == "manual"

    listed = await api_client.get("/api/sensors")
    assert listed.json()[0]["name"] == "Camera"

    blank = await api_client.patch(f"/api/sensors/{sensor_id}", json={"name": "  "})
    assert blank.status_code == 422
    assert blank.json()["translation_key"] == "errors.sensor.name"

    missing = await api_client.patch("/api/sensors/missing", json={"name": "Nessuno"})
    assert missing.status_code == 404


class FakeTapo:
    def __init__(self, temperature_c: float = 21.4) -> None:
        self.temperature_c = temperature_c
        self.calls: list[tuple[str, str, str]] = []

    def hubs(self, timeout: float) -> list[object]:
        del timeout
        from app.adapters.sensors.tapo import TapoHub

        return [TapoHub(ip="192.168.1.84", mac="aa:bb:cc:dd:ee:02", model="H100", name="H100")]

    def children(self, host: str, username: str, password: str) -> list[object]:
        self.calls.append((host, username, password))
        from app.adapters.sensors.tapo import TapoChild

        return [
            TapoChild(
                child_id="child-1",
                name="Soggiorno",
                model="T310",
                temperature_c=self.temperature_c,
                humidity_pct=48,
            )
        ]


def test_tapo_sensors_can_be_chosen_and_polled() -> None:
    database = Database(":memory:")
    tapo = FakeTapo()
    service = SensorService(
        database=database,
        http=FakeHttp(),
        tapo=tapo,
        clock=FrozenClock(datetime(2026, 12, 2, 12, 0, tzinfo=UTC)),
        events=EventHub(),
    )

    found = service.discover_tapo(
        host="192.168.1.50",
        username="casa@example.com",
        password="secret-tapo",
    )

    assert found[0].name == "Soggiorno"
    assert found[0].temperature_c == 21.4
    assert tapo.calls == [("192.168.1.50", "casa@example.com", "secret-tapo")]
    sensor = service.add_sensor(
        name="Soggiorno",
        adapter_type="tapo",
        config={
            "host": "192.168.1.50",
            "username": "casa@example.com",
            "password": "secret-tapo",
            "child_id": "child-1",
        },
    )
    reading = service.poll(sensor.id)
    assert reading.temperature_c == 21.4
    assert reading.humidity_pct == 48
    service.poll_saved()
    assert len(tapo.calls) == 3
    database.close()


@pytest.mark.asyncio
async def test_a_saved_tapo_password_is_not_sent_back() -> None:
    database = Database(":memory:")
    app = create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)
    app.state.sensors = SensorService(
        database=database,
        http=FakeHttp(),
        tapo=FakeTapo(),
        events=EventHub(),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        created = await client.post(
            "/api/sensors",
            json={
                "name": "Soggiorno",
                "adapter_type": "tapo",
                "config": {
                    "host": "192.168.1.50",
                    "username": "casa@example.com",
                    "password": "secret-tapo",
                    "child_id": "child-1",
                },
            },
        )
        assert created.status_code == 201
        assert "password" not in created.json()["config"]
        assert created.json()["config"]["password_set"] is True
        found = await client.post(
            "/api/sensors/tapo",
            json={
                "host": "192.168.1.50",
                "username": "casa@example.com",
                "password": "secret-tapo",
            },
        )
        assert found.status_code == 200
        assert found.json()[0]["child_id"] == "child-1"
        assert "secret-tapo" not in found.text
        remembered = await client.post(
            "/api/sensors/tapo",
            json={"host": "192.168.1.50", "username": "casa@example.com", "password": ""},
        )
        assert remembered.status_code == 200
        assert remembered.json()[0]["child_id"] == "child-1"
        account = await client.get("/api/sensors/tapo/account")
        assert account.json() == {
            "host": "192.168.1.50",
            "username": "casa@example.com",
            "password_set": True,
        }
        assert "secret-tapo" not in account.text
        hubs = await client.post("/api/sensors/tapo/hubs", json={"timeout": 5})
        assert hubs.status_code == 200
        assert hubs.json() == [
            {
                "ip": "192.168.1.84",
                "mac": "aa:bb:cc:dd:ee:02",
                "model": "H100",
                "name": "H100",
            }
        ]
    database.close()


def test_a_new_tapo_sensor_reuses_the_saved_hub_password() -> None:
    database = Database(":memory:")
    service = SensorService(database=database, http=FakeHttp())
    service.add_sensor(
        name="Sensore Sala",
        adapter_type="tapo",
        config={
            "host": "192.168.1.84",
            "username": "casa@example.com",
            "password": "secret-tapo",
            "child_id": "sala",
        },
    )

    camera = service.add_sensor(
        name="Sensore Camera",
        adapter_type="tapo",
        config={
            "host": "192.168.1.84",
            "username": "casa@example.com",
            "password": "",
            "child_id": "camera",
        },
    )

    assert camera.config["password"] == "secret-tapo"
    assert camera.config["child_id"] == "camera"
    database.close()


def test_two_tapo_sensors_on_one_hub_are_read_together() -> None:
    database = Database(":memory:")
    tapo = FakeTapo()
    tapo.children = lambda host, username, password: _two_children(tapo, host, username, password)  # type: ignore[method-assign]
    service = SensorService(database=database, http=FakeHttp(), tapo=tapo, events=EventHub())
    for child_id, name in (("child-1", "Soggiorno"), ("child-2", "Camera")):
        service.add_sensor(
            name=name,
            adapter_type="tapo",
            config={
                "host": "192.168.1.50",
                "username": "casa@example.com",
                "password": "secret-tapo",
                "child_id": child_id,
            },
        )

    service.poll_saved()

    assert len(tapo.calls) == 1
    stored = {
        item.id: service.readings(item.id)[0].temperature_c for item in database.list_sensors()
    }
    assert set(stored.values()) == {21.4, 19.0}
    database.close()


def _two_children(tapo: FakeTapo, host: str, username: str, password: str) -> list[object]:
    tapo.calls.append((host, username, password))
    from app.adapters.sensors.tapo import TapoChild

    return [
        TapoChild("child-1", "Soggiorno", "T310", 21.4, 48),
        TapoChild("child-2", "Camera", "T315", 19.0, 40),
    ]


def test_a_failing_sensor_is_logged_once_until_it_recovers() -> None:
    database = Database(":memory:")
    tapo = FakeTapo()
    tapo.fail = True

    def children(host: str, username: str, password: str) -> list[object]:
        tapo.calls.append((host, username, password))
        if tapo.fail:
            raise SensorPollFailed()
        return FakeTapo.children(tapo, host, username, password)

    tapo.children = children  # type: ignore[method-assign]
    seen: list[dict[str, object]] = []
    hub = EventHub()
    hub.listen(seen.append)
    service = SensorService(database=database, http=FakeHttp(), tapo=tapo, events=hub)
    sensor = service.add_sensor(
        name="Soggiorno",
        adapter_type="tapo",
        config={
            "host": "192.168.1.50",
            "username": "casa@example.com",
            "password": "secret-tapo",
            "child_id": "child-1",
        },
    )

    service.poll_saved()
    service.poll_saved()
    tapo.fail = False
    service.poll_saved()
    tapo.fail = True
    service.poll_saved()

    failed = [item for item in seen if item.get("type") == "sensor.poll_failed"]
    assert len(failed) == 2
    assert failed[0]["sensor_id"] == sensor.id
    database.close()


@pytest.mark.asyncio
async def test_http_headers_are_not_returned() -> None:
    database = Database(":memory:")
    app = create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        created = await client.post(
            "/api/sensors",
            json={
                "name": "HTTP",
                "adapter_type": "http_json",
                "config": {
                    "url": "http://sensor.local/status",
                    "headers": {"Authorization": "Bearer sensor-token"},
                },
            },
        )
        assert created.status_code == 201
        assert "sensor-token" not in created.text
        assert created.json()["config"]["headers"]["Authorization"] == "***"
    database.close()


def test_a_sensor_used_by_follow_cannot_be_deleted() -> None:
    from app.domain.records import Codec, Device, FollowMeProfile

    database = Database(":memory:")
    now = datetime(2026, 12, 2, tzinfo=UTC)
    database.add_device(
        Device(
            id="room-device",
            name="Sala",
            ip="192.168.1.20",
            mac="aa:bb:cc:dd:ee:01",
            model="rm4_mini",
            devtype=0x51DA,
            auth_state="authenticated",
            last_seen_at=None,
            created_at=now,
        )
    )
    database.add_codec(Codec(id="cod-1", name="Tabella", type="lookup_table", config={"rows": []}))
    service = SensorService(database=database, http=FakeHttp(), events=EventHub())
    sensor = service.add_sensor(name="Stanza", adapter_type="manual")
    database.add_profile(
        FollowMeProfile(
            id="pro-1",
            name="Segui",
            device_id="room-device",
            sensor_id=sensor.id,
            codec_id="cod-1",
            interval_seconds=180,
            stale_after_seconds=900,
            temp_min_c=-10,
            temp_max_c=50,
            activation_code_id=None,
            mode="dry_run",
            enabled=False,
        )
    )

    with pytest.raises(Exception) as caught:
        service.delete_sensor(sensor.id)

    assert getattr(caught.value, "translation_key", None) == "errors.sensor.in_use"
    assert service.list_sensors()[0].id == sensor.id
    database.close()
