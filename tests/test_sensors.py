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

    stored = await api_client.post(
        f"/api/sensors/{sensor_id}/readings",
        json={"temperature_c": 21.5, "humidity_pct": 40},
    )
    assert stored.status_code == 201

    listed = await api_client.get(f"/api/sensors/{sensor_id}/readings")
    assert listed.status_code == 200
    assert listed.json()[0]["temperature_c"] == 21.5

    ble = await api_client.post("/api/sensors", json={"name": "BLE", "adapter_type": "ble"})
    refused = await api_client.post(
        f"/api/sensors/{ble.json()['id']}/readings",
        json={"temperature_c": 1},
    )
    assert refused.status_code == 501
    assert refused.json()["translation_key"] == "errors.sensor.ble"
