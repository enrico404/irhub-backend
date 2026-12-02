import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.domain.errors import ValidationError
from app.ir.frames import IrFrameError, decode_pulses, frame_from_hex


@dataclass(frozen=True)
class Analysis:
    total: int
    checksum_matches: dict[str, int]
    consistent: list[str]
    varying_indexes: list[int]
    pulse_matches: int | None


def analyze_frames(
    frames: Sequence[bytes],
    pulses: Sequence[tuple[int, ...] | None] | None = None,
) -> Analysis:
    if not frames:
        raise ValidationError("errors.analyze.empty", "At least one frame is required")
    if pulses is not None and len(pulses) != len(frames):
        raise ValidationError("errors.analyze.pulses", "Each frame needs its own pulse list")
    matches = {name: 0 for name in _CHECKSUMS}
    for frame in frames:
        if not frame:
            continue
        body, last = frame[:-1], frame[-1]
        for name, function in _CHECKSUMS.items():
            if function(body) == last:
                matches[name] += 1
    width = min(len(frame) for frame in frames)
    varying = [index for index in range(width) if len({frame[index] for frame in frames}) > 1]
    pulse_matches = _pulse_matches(frames, pulses)
    return Analysis(
        total=len(frames),
        checksum_matches=matches,
        consistent=[name for name, count in matches.items() if count == len(frames)],
        varying_indexes=varying,
        pulse_matches=pulse_matches,
    )


def parse_frame_hex(value: str) -> bytes:
    text = value.strip().lower().removeprefix("0x")
    if not text or len(text) % 2 or any(character not in "0123456789abcdef" for character in text):
        raise ValidationError("errors.analyze.hex", "Frame hex is invalid")
    return bytes.fromhex(text)


def analyze_path(path: Path) -> Analysis:
    frames: list[bytes] = []
    pulses: list[tuple[int, ...] | None] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        frames.append(parse_frame_hex(str(item["hex"])))
        raw_pulses = item.get("pulses_us")
        pulses.append(None if raw_pulses is None else tuple(int(pulse) for pulse in raw_pulses))
    return analyze_frames(frames, pulses)


def _pulse_matches(
    frames: Sequence[bytes],
    pulses: Sequence[tuple[int, ...] | None] | None,
) -> int | None:
    if pulses is None:
        return None
    matches = 0
    for frame, expected in zip(frames, pulses, strict=True):
        if expected is None:
            continue
        try:
            decoded = tuple(decode_pulses(frame_from_hex(frame.hex())))
        except (IrFrameError, ValueError):
            continue
        if decoded == expected:
            matches += 1
    return matches


def checksum(name: str, body: bytes) -> int:
    try:
        function = _CHECKSUMS[name]
    except KeyError as err:
        raise ValidationError("errors.analyze.checksum", "Unknown checksum") from err
    return function(body)


def _sum(body: bytes) -> int:
    return sum(body) & 0xFF


def _xor(body: bytes) -> int:
    value = 0
    for byte in body:
        value ^= byte
    return value


def _nibble_sum(body: bytes) -> int:
    total = 0
    for byte in body:
        total += (byte >> 4) + (byte & 0x0F)
    return total & 0xFF


def _complement(body: bytes) -> int:
    return (-sum(body)) & 0xFF


def _crc8(body: bytes) -> int:
    """CRC-8 with polynomial 0x07 and initial value 0. A hypothesis, not a brand checksum."""
    crc = 0
    for byte in body:
        crc ^= byte
        for _bit in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


_CHECKSUMS = {
    "sum": _sum,
    "xor": _xor,
    "nibble_sum": _nibble_sum,
    "complement": _complement,
    "crc8": _crc8,
}
