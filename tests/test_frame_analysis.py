from pathlib import Path

import httpx
import pytest

from app.adapters.storage import Database
from app.domain.errors import ValidationError
from app.domain.settings import settings_from_mapping
from app.main import create_app
from app.services.frame_analysis import analyze_frames, analyze_path, checksum, parse_frame_hex
from tools.analyze_frames import main

FIXTURE = Path("tools/fixtures/captures.jsonl")


def _frame(name: str, body: bytes) -> bytes:
    return body + bytes([checksum(name, body)])


def test_each_checksum_explains_a_frame_built_for_it() -> None:
    bodies = {
        "sum": bytes([0x10, 0x10]),
        "xor": bytes([0x01, 0x02, 0x03]),
        "nibble_sum": bytes([0x1F]),
        "complement": bytes([0x01]),
        "crc8": bytes([0x31, 0x32, 0x33]),
    }
    for name, body in bodies.items():
        report = analyze_frames([_frame(name, body)])
        assert report.checksum_matches[name] == 1
        assert name in report.consistent

    mixed = analyze_frames([_frame("sum", bytes([0x10, 0x11])), _frame("sum", bytes([0x10, 0x12]))])
    assert mixed.consistent == ["sum"]
    assert mixed.varying_indexes == [1, 2]
    assert mixed.pulse_matches is None


def test_invalid_hex_and_empty_input_are_rejected() -> None:
    with pytest.raises(ValidationError):
        parse_frame_hex("zz")
    with pytest.raises(ValidationError):
        analyze_frames([])
    with pytest.raises(ValidationError):
        checksum("sha", b"\x01")


def test_synthetic_captures_round_trip_their_pulses(capsys: pytest.CaptureFixture[str]) -> None:
    report = analyze_path(FIXTURE)
    assert report.total == 2
    assert report.pulse_matches == 2
    assert report.varying_indexes

    assert main(["analyze", str(FIXTURE)]) == 0
    printed = capsys.readouterr().out
    assert "frames 2" in printed
    assert "pulses 2/2" in printed


@pytest.mark.asyncio
async def test_analyze_endpoint_reports_a_sum_checksum() -> None:
    database = Database(":memory:")
    app = create_app(settings_from_mapping({"ACCESS_TOKEN": "local-secret"}), database=database)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.headers["Authorization"] = "Bearer local-secret"
        response = await client.post(
            "/api/codecs/analyze",
            json={"frames": [{"label": "21", "hex": "101020"}]},
        )
    assert response.status_code == 200
    assert response.json()["consistent"] == ["sum"]
    database.close()
