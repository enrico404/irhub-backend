from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.errors import DeviceNotFound, FollowMeConflict, SensorNotFound, ValidationError
from app.domain.records import Code, Codec, Device, Reading, Remote, Sensor
from app.domain.settings import settings_from_mapping
from app.ir.frames import decode_pulses, encode_pulses, frame_to_hex
from app.main import create_app
from app.runtime import EventHub
from app.services.codecs import (
    LookupTableCodec,
    MideaFollowMeCodec,
    SyntheticProtocolCodec,
    codec_for,
    encode_midea_frame,
    is_midea_active_frame,
)
from app.services.follow_me import FollowMeEngine

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


class FrozenClock:
    def now(self) -> datetime:
        return NOW


class Sender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes]] = []

    def send(self, device_id: str, frame: bytes) -> None:
        if device_id == "bad":
            raise RuntimeError("offline")
        self.sent.append((device_id, frame))


def _packet(pulses: list[int]) -> tuple[bytes, str, tuple[int, ...]]:
    frame = encode_pulses(pulses)
    return frame, frame_to_hex(frame), tuple(decode_pulses(frame))


def _device(device_id: str, mac: str) -> Device:
    return Device(
        id=device_id,
        name=device_id,
        ip="192.168.1.20" if device_id != "bad" else "192.168.1.21",
        mac=mac,
        model="rm4_mini",
        devtype=0x51DA,
        auth_state="authenticated",
        last_seen_at=None,
        created_at=NOW,
    )


def _seed() -> tuple[Database, bytes, bytes]:
    database = Database(":memory:")
    warm, warm_hex, warm_pulses = _packet([560, 1690])
    off, off_hex, off_pulses = _packet([900, 900])
    database.add_device(_device("room-device", "aa:bb:cc:dd:ee:01"))
    database.add_device(_device("bad", "aa:bb:cc:dd:ee:02"))
    database.add_sensor(Sensor(id="room", name="Stanza", adapter_type="manual", config={}))
    database.add_sensor(Sensor(id="other", name="Altra", adapter_type="manual", config={}))
    database.add_remote(
        Remote(
            id="remote",
            device_id="room-device",
            name="Clima",
            icon="ac",
            sort_order=0,
            power="on",
        )
    )
    database.add_code(
        Code(
            id="warm",
            remote_id="remote",
            name="Caldo",
            frame_hex=warm_hex,
            pulses_us=warm_pulses,
            label=None,
            created_at=NOW,
        )
    )
    database.add_code(
        Code(
            id="off",
            remote_id="remote",
            name="Spento",
            frame_hex=off_hex,
            pulses_us=off_pulses,
            label=None,
            created_at=NOW,
        )
    )
    return database, warm, off


def _engine(database: Database) -> tuple[FollowMeEngine, Sender]:
    sender = Sender()
    return FollowMeEngine(database=database, send=sender.send, clock=FrozenClock()), sender


def _reading(
    database: Database, temperature: float, when: datetime, sensor_id: str = "room"
) -> None:
    database.add_reading(
        Reading(
            id=when.strftime("%H%M%S%f") + sensor_id,
            sensor_id=sensor_id,
            temperature_c=temperature,
            humidity_pct=None,
            recorded_at=when,
        )
    )


def _set_power(
    database: Database,
    power: str,
    remote_id: str = "remote",
    *,
    sensor_id: str | None = None,
) -> None:
    current = database.get_remote(remote_id)
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name=current.name,
            icon=current.icon,
            sort_order=current.sort_order,
            sensor_id=current.sensor_id if sensor_id is None else sensor_id,
            target_c=current.target_c,
            fan_level=current.fan_level,
            power=power,
            brand=current.brand,
        )
    )


def _midea_silent(frame: bytes) -> bool:
    """The no-beep Follow Me update is the byte with the high bit set (0xC0 + degrees)."""
    return (_decode_midea_bytes(frame)[2] & 0x80) != 0


def test_lookup_uses_the_nearest_learned_frame() -> None:
    warm, warm_hex, _warm_pulses = _packet([560, 1690])
    _cool, cool_hex, _cool_pulses = _packet([900, 900])
    codec = LookupTableCodec(
        {
            "tolerance_c": 0.5,
            "rows": [
                {"temperature_c": 21, "frame_hex": warm_hex},
                {"temperature_c": 23, "frame_hex": cool_hex},
            ],
        }
    )

    assert codec.frame_for(21.4) == warm
    assert codec.frame_for(22) is None
    tie = LookupTableCodec(
        {
            "tolerance_c": 1,
            "rows": [
                {"temperature_c": 21, "frame_hex": warm_hex},
                {"temperature_c": 23, "frame_hex": cool_hex},
            ],
        }
    )
    assert tie.frame_for(22) == warm
    with pytest.raises(ValidationError):
        LookupTableCodec({"rows": [{"temperature_c": 21, "frame_hex": "zz"}]})
    with pytest.raises(ValidationError):
        LookupTableCodec({"tolerance_c": -1, "rows": []})
    with pytest.raises(ValidationError):
        LookupTableCodec({"rows": []})
    with pytest.raises(ValidationError):
        LookupTableCodec({"rows": ["no"]})
    with pytest.raises(ValidationError):
        LookupTableCodec({"rows": [{"temperature_c": True, "frame_hex": warm_hex}]})
    with pytest.raises(ValidationError):
        LookupTableCodec({"rows": [{"temperature_c": 21, "frame_hex": 1}]})


def test_synthetic_protocol_changes_with_temperature_and_is_not_a_brand_codec() -> None:
    codec = SyntheticProtocolCodec({"scale": 2, "offset": 0})

    assert codec.frame_for(21) != codec.frame_for(22)
    assert codec.frame_for(21) == codec.frame_for(21)
    assert codec.frame_for(200) is None
    with pytest.raises(ValidationError):
        SyntheticProtocolCodec({"scale": 0, "offset": 0})
    with pytest.raises(ValidationError):
        SyntheticProtocolCodec({"scale": 1, "offset": True})
    stored = Codec(id="codec", name="Sintetico", type="protocol", config={"scale": 1, "offset": 0})
    assert codec_for(stored).frame_for(21) is not None


def _decode_midea_bytes(frame: bytes) -> list[int]:
    pulses = decode_pulses(frame)
    bits: list[int] = []
    for index in range(0, len(pulses) - 1, 2):
        mark, space = pulses[index], pulses[index + 1]
        if mark > 2000 or space > 3000:
            continue
        bits.append(1 if space > mark * 2 else 0)
        if len(bits) == 48:
            break
    return [
        sum(bits[start + offset] << (7 - offset) for offset in range(8))
        for start in range(0, 48, 8)
    ]


def test_midea_follow_me_codec_builds_activation_and_silent_frames() -> None:
    codec = MideaFollowMeCodec({"protocol": "midea_follow_me"})
    on_19 = codec.activation_frame_for(19.2)
    on_20 = codec.activation_frame_for(19.8)
    silent_20 = codec.frame_for(20.1)

    assert on_19 is not None
    assert on_20 is not None
    assert silent_20 is not None
    assert _decode_midea_bytes(on_19) == [0xBA, 0x45, 0x53, 0xAC, 0x6E, 0x91]
    assert _decode_midea_bytes(on_20) == [0xBA, 0x45, 0x54, 0xAB, 0x6E, 0x91]
    assert _decode_midea_bytes(silent_20) == [0xBA, 0x45, 0xD4, 0x2B, 0x6E, 0x91]
    assert codec.frame_for(-1) is None
    assert codec.frame_for(38) is None
    assert is_midea_active_frame(encode_midea_frame(0xB2, 0x3F, 0x6C)) is True
    assert is_midea_active_frame(encode_midea_frame(0xB2, 0x7B, 0xE0)) is False
    assert is_midea_active_frame(on_20) is False
    with pytest.raises(ValidationError):
        MideaFollowMeCodec({"protocol": "midea_follow_me", "tail_byte": 300})


def test_midea_follow_me_profile_activates_then_sends_silent_updates() -> None:
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Midea Sala",
        type="protocol",
        config={"protocol": "midea_follow_me", "tail_byte": 0x6E},
    )
    _reading(database, 19.3, NOW)
    profile = engine.add_profile(
        name="Segui Sala",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=180,
        mode="live",
        enabled=True,
    )

    first = engine.activate(profile.id, NOW)
    assert first.health == "ok"
    assert first.reported_c == 19.0
    assert first.sensor_c == 19.3
    assert len(sender.sent) == 1
    assert _decode_midea_bytes(sender.sent[0][1]) == [0xBA, 0x45, 0x53, 0xAC, 0x6E, 0x91]

    # Before 180s interval, nothing else is sent
    engine.tick(NOW + timedelta(seconds=60))
    assert len(sender.sent) == 1

    # At 180s interval with updated sensor reading, sends silent frame (0xC0 + 20 = 0xD4)
    _reading(database, 20.2, NOW + timedelta(seconds=175))
    engine.tick(NOW + timedelta(seconds=180))
    assert len(sender.sent) == 2
    assert _decode_midea_bytes(sender.sent[1][1]) == [0xBA, 0x45, 0xD4, 0x2B, 0x6E, 0x91]
    assert engine.status()[0].reported_c == 20.0

    # After power_on, sends activation frame (0x40 + 20 = 0x54) again
    engine.power_on("room-device", NOW + timedelta(seconds=210))
    assert len(sender.sent) == 3
    assert _decode_midea_bytes(sender.sent[2][1]) == [0xBA, 0x45, 0x54, 0xAB, 0x6E, 0x91]
    database.close()


def test_the_follow_switch_uses_the_beep_and_later_updates_stay_silent() -> None:
    """Turning Follow Me on from the Clima screen beeps once, then stays silent."""
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Midea Sala",
        type="protocol",
        config={"protocol": "midea_follow_me", "tail_byte": 0x6E},
    )
    _reading(database, 19.3, NOW)
    profile = engine.add_profile(
        name="Segui Sala",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=180,
        mode="live",
        enabled=True,
    )

    # Turning the switch on: one activation with the beep (0x40 + 19 = 0x53).
    status = engine.activate(profile.id, NOW)
    assert status.health == "ok"
    assert len(sender.sent) == 1
    assert _decode_midea_bytes(sender.sent[0][1])[2] == 0x53

    # Every later update is silent (0xC0 + 19 = 0xD3), so no second beep.
    _reading(database, 19.4, NOW + timedelta(seconds=175))
    engine.tick(NOW + timedelta(seconds=180))
    assert len(sender.sent) == 2
    assert _decode_midea_bytes(sender.sent[1][1])[2] == 0xD3

    engine.tick(NOW + timedelta(seconds=360))
    assert len(sender.sent) == 3
    assert _decode_midea_bytes(sender.sent[2][1])[2] == 0xD3
    database.close()


def test_live_profile_waits_between_activation_and_temperature_frames() -> None:
    database, warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "tolerance_c": 0.5,
            "rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}],
        },
    )
    _reading(database, 21.2, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        stale_after_seconds=900,
        activation_code_id="off",
        mode="live",
        enabled=True,
    )

    assert engine.tick(NOW)[0].detail == "activation"
    assert sender.sent == [("room-device", off)]
    engine.tick(NOW + timedelta(seconds=10))
    assert sender.sent == [("room-device", off)]
    engine.tick(NOW + timedelta(seconds=20))
    assert sender.sent == [("room-device", off), ("room-device", warm)]
    engine.tick(NOW + timedelta(seconds=40))
    assert len(sender.sent) == 2
    running = engine.tick(NOW + timedelta(seconds=80))
    assert sender.sent[-1] == ("room-device", warm)
    assert len(sender.sent) == 3
    assert running[0].state == "running"
    database.close()


def test_dry_run_records_the_frame_without_sending_it() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Prova",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        mode="dry_run",
        enabled=True,
    )

    status = engine.tick(NOW)

    assert sender.sent == []
    assert engine.planned == [("room-device", warm)]
    assert status[0].state == "running"
    database.close()


def test_a_stale_sensor_sends_the_power_off_frame_once() -> None:
    database, _warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(name="Vuoto", type="protocol", config={"scale": 1, "offset": 0})
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        stale_after_seconds=30,
        fallback_code_id="off",
        mode="live",
        enabled=True,
    )

    engine.tick(NOW + timedelta(seconds=40))
    engine.tick(NOW + timedelta(seconds=80))

    assert sender.sent == [("room-device", off)]
    assert engine.status()[0].state == "degraded"
    assert engine.status()[0].detail == "stale"
    database.close()


def test_power_off_waits_for_the_twenty_second_limit() -> None:
    database, warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        stale_after_seconds=5,
        fallback_code_id="off",
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.tick(NOW + timedelta(seconds=10))
    assert sender.sent == [("room-device", warm)]
    engine.tick(NOW + timedelta(seconds=20))
    assert sender.sent == [("room-device", warm), ("room-device", off)]
    database.close()


def test_a_temperature_outside_the_range_does_not_send() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 60, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 60, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    status = engine.tick(NOW)

    assert sender.sent == []
    assert status[0].detail == "range"
    database.close()


def test_only_one_profile_can_be_active_on_a_device() -> None:
    database, warm, _off = _seed()
    engine, _sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    first = engine.add_profile(
        name="Uno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        enabled=True,
    )
    second = engine.add_profile(
        name="Due",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        enabled=False,
    )

    with pytest.raises(FollowMeConflict):
        engine.set_enabled(second.id, True)
    engine.set_enabled(first.id, False)
    enabled = engine.set_enabled(second.id, True)
    assert enabled.enabled is True
    with pytest.raises(ValidationError):
        engine.set_enabled("missing", True)
    database.close()


def test_two_climates_follow_their_own_sensors() -> None:
    """Sala and camera each keep their sensor, their Broadlink, and their own log line."""
    database, warm, cool = _seed()
    database.add_device(_device("camera-device", "aa:bb:cc:dd:ee:03"))
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_remote(
        Remote(
            id="sala",
            device_id="room-device",
            name="Condizionatore sala",
            icon="climate",
            sort_order=1,
            sensor_id="room",
            fan_level="2",
            power="on",
        )
    )
    database.add_remote(
        Remote(
            id="camera-ac",
            device_id="camera-device",
            name="Condizionatore camera",
            icon="climate",
            sort_order=0,
            sensor_id="camera",
            fan_level="3",
            power="on",
        )
    )
    _reading(database, 21, NOW, "room")
    _reading(database, 23, NOW, "camera")
    hub = EventHub()
    queue = hub.subscribe()
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock(), events=hub)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "rows": [
                {"temperature_c": 21, "frame_hex": frame_to_hex(warm)},
                {"temperature_c": 23, "frame_hex": frame_to_hex(cool)},
            ]
        },
    )
    engine.add_profile(
        name="Segui sala",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )
    engine.add_profile(
        name="Segui camera",
        device_id="camera-device",
        sensor_id="camera",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    statuses = engine.tick(NOW)

    assert [item.state for item in statuses] == ["running", "running"]
    assert sender.sent == [("camera-device", cool), ("room-device", warm)]
    noted = [queue.get_nowait(), queue.get_nowait()]
    assert {(item["type"], item["remote_id"], item["sensor_id"]) for item in noted} == {
        ("follow.sent", "sala", "room"),
        ("follow.sent", "camera-ac", "camera"),
    }
    database.close()


def test_a_reassociated_sensor_drives_the_silent_frame() -> None:
    """The silent frame follows the sensor now linked to the air conditioner.

    Swapping the physical sensors and pointing the climate at the other one
    leaves the old sensor on the Follow Me profile. The next silent signal
    must carry the temperature of the sensor the climate uses now.
    """
    database, warm, cool = _seed()
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    current = database.get_remote("remote")
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name="Condizionatore camera",
            icon="climate",
            sort_order=current.sort_order,
            sensor_id="camera",
            target_c=current.target_c,
            fan_level=current.fan_level,
            power="on",
        )
    )
    _reading(database, 21, NOW, "room")
    _reading(database, 18, NOW, "camera")
    hub = EventHub()
    queue = hub.subscribe()
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock(), events=hub)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "rows": [
                {"temperature_c": 21, "frame_hex": frame_to_hex(warm)},
                {"temperature_c": 18, "frame_hex": frame_to_hex(cool)},
            ]
        },
    )
    engine.add_profile(
        name="Segui camera",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)

    assert sender.sent == [("room-device", cool)]
    noted = queue.get_nowait()
    assert noted["type"] == "follow.sent"
    assert noted["sensor_id"] == "camera"
    assert noted["remote_id"] == "remote"
    assert database.get_profile(noted["profile_id"]).sensor_id == "camera"
    database.close()


def test_swapped_sensors_on_one_broadlink_follow_each_climate_name() -> None:
    """Two climates on one Broadlink keep the sensor each one is linked to now.

    After the sensors are exchanged, each Follow Me profile still names the
    climate it was created for and still stores the other sensor. The silent
    signal has to follow the link, not that stored sensor.
    """
    database, warm, cool = _seed()
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_sensor(Sensor(id="sala", name="Sensore sala", adapter_type="manual", config={}))
    current = database.get_remote("remote")
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name="Condizionatore camera",
            icon="climate",
            sort_order=0,
            sensor_id="camera",
            target_c=current.target_c,
            fan_level=current.fan_level,
            power="on",
        )
    )
    database.add_remote(
        Remote(
            id="sala-ac",
            device_id="room-device",
            name="Condizionatore sala",
            icon="climate",
            sort_order=1,
            sensor_id="sala",
            power="on",
        )
    )
    _reading(database, 21, NOW, "sala")
    _reading(database, 18, NOW, "camera")
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock())
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "rows": [
                {"temperature_c": 21, "frame_hex": frame_to_hex(warm)},
                {"temperature_c": 18, "frame_hex": frame_to_hex(cool)},
            ]
        },
    )
    engine.add_profile(
        name="Segui Condizionatore camera",
        device_id="room-device",
        sensor_id="sala",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )
    engine.add_profile(
        name="Segui Condizionatore sala",
        device_id="room-device",
        sensor_id="camera",
        codec_id=codec.id,
        mode="live",
        enabled=False,
    )

    engine.tick(NOW)

    assert sender.sent == [("room-device", cool)]
    database.close()


def test_segui_follows_the_conditioners_sensor_after_the_climate_is_renamed() -> None:
    """The silent frame keeps using the sensor attached to that conditioner.

    The first signal can find the climate by its name. Renaming the climate and
    attaching another sensor must still send that sensor, not the one Segui stored.
    """
    database, warm, cool = _seed()
    studio, studio_hex, _studio_pulses = _packet([400, 400])
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_sensor(Sensor(id="sala", name="Sensore sala", adapter_type="manual", config={}))
    database.add_sensor(
        Sensor(id="studio", name="Sensore studio", adapter_type="manual", config={})
    )
    current = database.get_remote("remote")
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name="Condizionatore camera",
            icon="climate",
            sort_order=0,
            sensor_id="camera",
            target_c=current.target_c,
            fan_level=current.fan_level,
            power="on",
        )
    )
    database.add_remote(
        Remote(
            id="sala-ac",
            device_id="room-device",
            name="Condizionatore sala",
            icon="climate",
            sort_order=1,
            sensor_id="sala",
            power="on",
        )
    )
    _reading(database, 21, NOW, "sala")
    _reading(database, 18, NOW, "camera")
    _reading(database, 16, NOW, "studio")
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock())
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "rows": [
                {"temperature_c": 21, "frame_hex": frame_to_hex(warm)},
                {"temperature_c": 18, "frame_hex": frame_to_hex(cool)},
                {"temperature_c": 16, "frame_hex": studio_hex},
            ]
        },
    )
    profile = engine.add_profile(
        name="Segui Condizionatore camera",
        device_id="room-device",
        sensor_id="sala",
        codec_id=codec.id,
        interval_seconds=60,
        mode="live",
        enabled=True,
    )
    engine.add_profile(
        name="Segui Condizionatore sala",
        device_id="room-device",
        sensor_id="camera",
        codec_id=codec.id,
        mode="live",
        enabled=False,
    )

    engine.tick(NOW)
    assert sender.sent == [("room-device", cool)]

    renamed = database.get_remote("remote")
    assert renamed is not None
    database.update_remote(
        Remote(
            id=renamed.id,
            device_id=renamed.device_id,
            name="Camera",
            icon=renamed.icon,
            sort_order=renamed.sort_order,
            sensor_id="studio",
            target_c=renamed.target_c,
            fan_level=renamed.fan_level,
            power="on",
        )
    )

    engine.tick(NOW + timedelta(seconds=60))

    assert sender.sent[-1] == ("room-device", studio)
    stored = database.get_profile(profile.id)
    assert stored is not None
    assert stored.remote_id == "remote"
    assert stored.sensor_id == "studio"
    database.close()


def test_a_sensorless_climate_is_not_bound_to_the_other_air_conditioner() -> None:
    """The only conditioner that already has a sensor must not capture the other Segui.

    Camera's profile is named for camera, but camera has no sensor yet and sala does.
    Attaching camera's sensor afterwards must drive camera, not stay latched to sala.
    """
    database, warm, cool = _seed()
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_sensor(Sensor(id="sala", name="Sensore sala", adapter_type="manual", config={}))
    current = database.get_remote("remote")
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name="Condizionatore camera",
            icon="climate",
            sort_order=0,
            sensor_id=None,
            target_c=current.target_c,
            fan_level=current.fan_level,
            power="on",
        )
    )
    database.add_remote(
        Remote(
            id="sala-ac",
            device_id="room-device",
            name="Condizionatore sala",
            icon="climate",
            sort_order=1,
            sensor_id="sala",
        )
    )
    _reading(database, 21, NOW, "sala")
    _reading(database, 18, NOW + timedelta(seconds=60), "camera")
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock())
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "rows": [
                {"temperature_c": 21, "frame_hex": frame_to_hex(warm)},
                {"temperature_c": 18, "frame_hex": frame_to_hex(cool)},
            ]
        },
    )
    profile = engine.add_profile(
        name="Segui Condizionatore camera",
        device_id="room-device",
        sensor_id="sala",
        codec_id=codec.id,
        interval_seconds=60,
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    stored = database.get_profile(profile.id)
    assert stored is not None
    assert stored.remote_id != "sala-ac"

    linked = database.get_remote("remote")
    assert linked is not None
    database.update_remote(
        Remote(
            id=linked.id,
            device_id=linked.device_id,
            name=linked.name,
            icon=linked.icon,
            sort_order=linked.sort_order,
            sensor_id="camera",
            target_c=linked.target_c,
            fan_level=linked.fan_level,
            power="on",
        )
    )
    engine.tick(NOW + timedelta(seconds=60))

    assert sender.sent[-1] == ("room-device", cool)
    stored = database.get_profile(profile.id)
    assert stored is not None
    assert stored.remote_id == "remote"
    assert stored.sensor_id == "camera"
    database.close()


def test_a_device_error_does_not_stop_the_other_profile() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW, "room")
    _reading(database, 21, NOW, "other")
    engine.add_profile(
        name="A",
        device_id="bad",
        sensor_id="other",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )
    engine.add_profile(
        name="B",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    statuses = engine.tick(NOW)

    assert statuses[0].state == "error"
    assert statuses[0].detail == "offline"
    assert sender.sent == [("room-device", warm)]
    database.close()


def test_an_unknown_temperature_does_not_send_a_frame() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={
            "tolerance_c": 0.5,
            "rows": [{"temperature_c": 30, "frame_hex": frame_to_hex(warm)}],
        },
    )
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    status = engine.tick(NOW)

    assert sender.sent == []
    assert status[0].detail == "codec"
    database.close()


def test_a_new_activation_waits_for_the_rate_limit() -> None:
    database, warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    profile = engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        activation_code_id="off",
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.set_enabled(profile.id, False)
    engine.set_enabled(profile.id, True)
    engine.tick(NOW + timedelta(seconds=5))
    assert sender.sent == [("room-device", off)]
    engine.tick(NOW + timedelta(seconds=20))
    assert sender.sent == [("room-device", off), ("room-device", off)]
    database.close()


def test_power_on_sends_activation_again_and_reports_health() -> None:
    database, warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21.4, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        activation_code_id="off",
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.tick(NOW + timedelta(seconds=20))
    assert sender.sent == [("room-device", off), ("room-device", warm)]
    sent = engine.status()[0]
    assert sent.health == "ok"
    assert sent.reported_c == 21
    assert sent.sensor_c == 21.4

    engine.power_on("room-device", NOW + timedelta(seconds=40))
    assert sender.sent[-1] == ("room-device", off)
    waiting = engine.status()[0]
    assert waiting.health == "waiting"
    assert waiting.detail == "activation"

    engine.tick(NOW + timedelta(seconds=60))
    assert sender.sent[-1] == ("room-device", warm)
    assert engine.status()[0].health == "ok"
    database.close()


def test_switching_off_another_remote_leaves_follow_me_running() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    current = database.get_remote("remote")
    assert current is not None
    database.update_remote(
        Remote(
            id=current.id,
            device_id=current.device_id,
            name=current.name,
            icon=current.icon,
            sort_order=current.sort_order,
            sensor_id="room",
            target_c=current.target_c,
            fan_level=current.fan_level,
            power="on",
        )
    )
    database.add_remote(
        Remote(id="tv", device_id="room-device", name="TV", icon="tv", sort_order=1)
    )
    engine.add_profile(
        name="Segui Clima",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.power_off("room-device", remote_id="tv")
    engine.tick(NOW + timedelta(seconds=60))

    assert [item.detail for item in engine.status()] == [None]
    assert len(sender.sent) == 2
    database.close()


def test_power_off_stops_silent_frames_until_the_next_power_on() -> None:
    database, warm, off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21.4, NOW)
    engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        activation_code_id="off",
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.tick(NOW + timedelta(seconds=20))
    assert sender.sent == [("room-device", off), ("room-device", warm)]

    engine.power_off("room-device")
    engine.tick(NOW + timedelta(minutes=5))
    engine.tick(NOW + timedelta(minutes=8))
    assert sender.sent == [("room-device", off), ("room-device", warm)]
    quiet = engine.status()[0]
    assert quiet.detail == "quiet"
    assert quiet.health == "off"

    engine.power_on("room-device", NOW + timedelta(minutes=9))
    assert sender.sent[-1] == ("room-device", off)
    engine.tick(NOW + timedelta(minutes=9, seconds=21))
    assert sender.sent[-1] == ("room-device", warm)
    database.close()


def _camera_profile(database: Database, engine: FollowMeEngine, *, power: str):
    _set_power(database, power, sensor_id="room")
    codec = engine.add_codec(
        name="Midea Camera",
        type="protocol",
        config={"protocol": "midea_follow_me", "tail_byte": 0x6E},
    )
    _reading(database, 19.3, NOW)
    return engine.add_profile(
        name="Segui Camera",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        stale_after_seconds=3600,
        mode="live",
        enabled=True,
        remote_id="remote",
    )


def test_a_silent_frame_is_not_sent_while_the_conditioner_is_off() -> None:
    """The camera sensor must not keep blasting silent updates at a unit that is off.

    Follow Me stays enabled after the morning schedule switches the unit off.
    The stored power is off. That is enough to withhold every silent frame,
    even when this process never saw the off button.
    """
    database, _warm, _off = _seed()
    hub = EventHub()
    queue = hub.subscribe()
    sender = Sender()
    engine = FollowMeEngine(database=database, send=sender.send, clock=FrozenClock(), events=hub)
    profile = _camera_profile(database, engine, power="off")

    engine.activate(profile.id, NOW)
    while not queue.empty():
        queue.get_nowait()
    sent_after_beep = len(sender.sent)
    _reading(database, 20.2, NOW + timedelta(seconds=50))
    for minutes in (1, 3, 6, 12, 30):
        engine.tick(NOW + timedelta(minutes=minutes))

    assert len(sender.sent) == sent_after_beep
    assert not any(_midea_silent(frame) for _device, frame in sender.sent)
    assert engine.planned == sender.sent
    assert queue.empty()
    quiet = engine.status()[0]
    assert quiet.detail == "quiet"
    assert quiet.health == "off"
    database.close()


def test_a_silent_frame_is_not_sent_while_power_was_never_recorded() -> None:
    """Unknown is not on. A silent frame waits until the conditioner is set to acceso."""
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    profile = _camera_profile(database, engine, power="unknown")

    engine.activate(profile.id, NOW)
    sent_after_beep = len(sender.sent)
    _reading(database, 20.2, NOW + timedelta(seconds=50))
    engine.tick(NOW + timedelta(seconds=60))
    engine.tick(NOW + timedelta(seconds=120))

    assert len(sender.sent) == sent_after_beep
    assert not any(_midea_silent(frame) for _device, frame in sender.sent)
    assert engine.status()[0].health == "off"
    database.close()


def test_a_silent_frame_is_sent_while_the_conditioner_is_on() -> None:
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    profile = _camera_profile(database, engine, power="on")

    engine.activate(profile.id, NOW)
    _reading(database, 20.2, NOW + timedelta(seconds=50))
    engine.tick(NOW + timedelta(seconds=60))

    assert len(sender.sent) == 2
    assert _midea_silent(sender.sent[-1][1])
    assert engine.status()[0].health == "ok"
    assert engine.status()[0].detail is None
    database.close()


def test_silent_frames_resume_when_the_stored_power_turns_on() -> None:
    """Turning the stored state back to on is what releases the next silent update.

    The in-memory pause is not involved: nobody called power_off or power_on.
    """
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    profile = _camera_profile(database, engine, power="on")

    engine.activate(profile.id, NOW)
    _reading(database, 20.2, NOW + timedelta(seconds=50))
    engine.tick(NOW + timedelta(seconds=60))
    assert _midea_silent(sender.sent[-1][1])

    _set_power(database, "off")
    _reading(database, 21.0, NOW + timedelta(seconds=110))
    engine.tick(NOW + timedelta(seconds=120))
    assert len(sender.sent) == 2
    assert engine.status()[0].health == "off"

    _set_power(database, "on")
    _reading(database, 21.4, NOW + timedelta(seconds=170))
    engine.tick(NOW + timedelta(seconds=180))

    assert len(sender.sent) == 3
    assert _midea_silent(sender.sent[-1][1])
    assert _decode_midea_bytes(sender.sent[-1][1])[2] == 0xD5
    assert engine.status()[0].health == "ok"
    database.close()


def test_a_restart_does_not_resume_silent_frames_for_an_off_camera() -> None:
    """A new process loses the in-memory pause. The stored off state still holds.

    This is the production trace: Sensore Camera kept sending follow.sent to
    Condizionatore Camera after the unit was already off.
    """
    database, _warm, _off = _seed()
    engine, sender = _engine(database)
    profile = _camera_profile(database, engine, power="on")
    engine.activate(profile.id, NOW)
    _reading(database, 20.2, NOW + timedelta(seconds=50))
    engine.tick(NOW + timedelta(seconds=60))
    assert any(_midea_silent(frame) for _device, frame in sender.sent)

    _set_power(database, "off")
    _reading(database, 18.6, NOW + timedelta(minutes=20))
    restarted, again = _engine(database)
    for minutes in (21, 25, 40):
        restarted.tick(NOW + timedelta(minutes=minutes))

    assert not any(_midea_silent(frame) for _device, frame in again.sent)
    assert restarted.status()[0].health == "off"
    assert restarted.status()[0].detail == "quiet"
    database.close()


def test_an_off_camera_does_not_stop_sala_from_sending_its_silent_frame() -> None:
    database, _warm, _off = _seed()
    database.add_device(_device("camera-device", "aa:bb:cc:dd:ee:03"))
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_remote(
        Remote(
            id="camera-ac",
            device_id="camera-device",
            name="Condizionatore camera",
            icon="climate",
            sort_order=0,
            sensor_id="camera",
            power="off",
        )
    )
    _set_power(database, "on", sensor_id="room")
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Midea",
        type="protocol",
        config={"protocol": "midea_follow_me", "tail_byte": 0x6E},
    )
    _reading(database, 21.2, NOW)
    _reading(database, 18.4, NOW, "camera")
    sala = engine.add_profile(
        name="Segui Sala",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        interval_seconds=60,
        mode="live",
        enabled=True,
        remote_id="remote",
    )
    camera = engine.add_profile(
        name="Segui Camera",
        device_id="camera-device",
        sensor_id="camera",
        codec_id=codec.id,
        interval_seconds=60,
        mode="live",
        enabled=True,
        remote_id="camera-ac",
    )

    engine.activate(sala.id, NOW)
    engine.activate(camera.id, NOW)
    _reading(database, 21.6, NOW + timedelta(seconds=50))
    _reading(database, 18.8, NOW + timedelta(seconds=50), "camera")
    engine.tick(NOW + timedelta(seconds=60))

    sala_frames = [frame for device_id, frame in sender.sent if device_id == "room-device"]
    camera_frames = [frame for device_id, frame in sender.sent if device_id == "camera-device"]
    assert any(_midea_silent(frame) for frame in sala_frames)
    assert not any(_midea_silent(frame) for frame in camera_frames)
    health = {item.profile_id: item.health for item in engine.status()}
    assert health[sala.id] == "ok"
    assert health[camera.id] == "off"
    database.close()


def test_the_sensor_link_blocks_a_silent_frame_when_that_conditioner_is_off() -> None:
    """A profile without remote_id still belongs to the conditioner that wears its sensor."""
    database, warm, _off = _seed()
    database.add_sensor(
        Sensor(id="camera", name="Sensore camera", adapter_type="manual", config={})
    )
    database.add_remote(
        Remote(
            id="camera-ac",
            device_id="room-device",
            name="Condizionatore camera",
            icon="climate",
            sort_order=1,
            sensor_id="camera",
            power="off",
        )
    )
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 18, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 18.2, NOW, "camera")
    engine.add_profile(
        name="Segui camera",
        device_id="room-device",
        sensor_id="camera",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)

    assert sender.sent == []
    assert engine.planned == []
    assert engine.status()[0].health == "off"
    database.close()


def test_a_lookup_frame_is_withheld_when_the_conditioner_is_off() -> None:
    database, warm, _off = _seed()
    _set_power(database, "off", sensor_id="room")
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21.1, NOW)
    engine.add_profile(
        name="Segui Camera",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
        remote_id="remote",
    )

    engine.tick(NOW)
    engine.tick(NOW + timedelta(seconds=60))

    assert sender.sent == []
    assert engine.planned == []
    assert engine.status()[0].detail == "quiet"
    database.close()


def test_a_dry_run_does_not_plan_a_silent_frame_when_the_conditioner_is_off() -> None:
    database, warm, _off = _seed()
    _set_power(database, "off", sensor_id="room")
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Segui Camera",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="dry_run",
        enabled=True,
        remote_id="remote",
    )

    engine.tick(NOW)

    assert sender.sent == []
    assert engine.planned == []
    database.close()


def test_turning_follow_back_on_does_not_wait_out_the_old_interval() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    profile = engine.add_profile(
        name="Soggiorno",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        mode="live",
        enabled=True,
    )

    engine.tick(NOW)
    engine.set_enabled(profile.id, False)
    engine.set_enabled(profile.id, True)
    engine.tick(NOW + timedelta(seconds=21))

    assert sender.sent == [("room-device", warm), ("room-device", warm)]
    database.close()


def test_a_disabled_profile_sends_nothing() -> None:
    database, warm, _off = _seed()
    engine, sender = _engine(database)
    codec = engine.add_codec(
        name="Tabella",
        type="lookup_table",
        config={"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
    )
    _reading(database, 21, NOW)
    engine.add_profile(
        name="Spento",
        device_id="room-device",
        sensor_id="room",
        codec_id=codec.id,
        enabled=False,
    )

    status = engine.tick(NOW)

    assert sender.sent == []
    assert status[0].state == "disabled"
    with pytest.raises(SensorNotFound):
        engine.add_profile(
            name="No", device_id="room-device", sensor_id="missing", codec_id=codec.id
        )
    with pytest.raises(ValidationError):
        engine.add_profile(name="No", device_id="room-device", sensor_id="room", codec_id="missing")
    with pytest.raises(DeviceNotFound):
        engine.add_profile(
            name="No",
            device_id="missing",
            sensor_id="room",
            codec_id=codec.id,
        )
    database.close()


@pytest.mark.asyncio
async def test_follow_me_profile_can_be_saved_over_http() -> None:
    database, warm, _off = _seed()
    app = create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        denied = await client.get("/api/follow-me", headers={"Authorization": "Bearer no"})
        assert denied.status_code == 401
        codec = await client.post(
            "/api/codecs",
            json={
                "name": "Tabella",
                "type": "lookup_table",
                "config": {"rows": [{"temperature_c": 21, "frame_hex": frame_to_hex(warm)}]},
            },
        )
        assert codec.status_code == 201
        created = await client.post(
            "/api/follow-me",
            json={
                "name": "Soggiorno",
                "device_id": "room-device",
                "sensor_id": "room",
                "codec_id": codec.json()["id"],
                "mode": "dry_run",
            },
        )
        assert created.status_code == 201
        assert created.json()["enabled"] is False
        listed = await client.get("/api/follow-me")
        assert listed.json()[0]["name"] == "Soggiorno"
        profile_id = created.json()["id"]
        enabled = await client.post(f"/api/follow-me/{profile_id}/enable")
        assert enabled.json()["enabled"] is True
        state = await client.get("/api/follow-me/status")
        assert state.json()[0]["state"] == "running"
        other = await client.post(
            "/api/follow-me",
            json={
                "name": "Secondo",
                "device_id": "room-device",
                "sensor_id": "room",
                "codec_id": codec.json()["id"],
                "enabled": True,
            },
        )
        assert other.status_code == 409
        assert other.json()["translation_key"] == "errors.follow_me.conflict"
        remaining = await client.get("/api/follow-me")
        assert [item["name"] for item in remaining.json()] == ["Soggiorno"]
    database.close()
