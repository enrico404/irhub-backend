from collections.abc import Mapping

from app.domain.errors import ValidationError
from app.domain.records import Codec
from app.ir.frames import IrFrameError, encode_pulses, frame_from_hex
from app.services.midea import midea_bytes

_MIDEA_HEADER_US = (4600, 4635)
_MIDEA_ZERO_US = (560, 595)
_MIDEA_ONE_US = (560, 1710)
_MIDEA_GAP_US = (560, 5490)
_MIDEA_END_US = (560, 109460)


def encode_midea_frame(lead: int, middle: int, tail: int) -> bytes:
    """Encode a 3-byte Midea command as a standard repeated BroadLink IR packet."""
    raw_bytes = (
        lead & 0xFF,
        (~lead) & 0xFF,
        middle & 0xFF,
        (~middle) & 0xFF,
        tail & 0xFF,
        (~tail) & 0xFF,
    )
    bits = [(byte >> shift) & 1 for byte in raw_bytes for shift in range(7, -1, -1)]
    pulses: list[int] = []
    for copy in range(2):
        pulses.extend(_MIDEA_HEADER_US)
        for bit in bits:
            pulses.extend(_MIDEA_ONE_US if bit else _MIDEA_ZERO_US)
        pulses.extend(_MIDEA_GAP_US if copy == 0 else _MIDEA_END_US)
    return encode_pulses(pulses)


def is_midea_active_frame(frame: bytes) -> bool:
    """Return True if frame is a standard Midea 0xB2 command that turns/keeps the AC on."""
    values = midea_bytes(frame, lead=0xB2)
    return values is not None and (values[2] & 0x0F) == 0x0F


class MideaFollowMeCodec:
    """Midea Follow Me protocol verified on RM4 captures.

    Logical 3-byte payload repeated twice with bitwise complements:
    - Activation (with beep):  0xBA, 0x40 + round(temp_c), tail_byte (default 0x6E)
    - Silent update (no beep): 0xBA, 0xC0 + round(temp_c), tail_byte (default 0x6E)
    """

    def __init__(self, config: Mapping[str, object]) -> None:
        tail = config.get("tail_byte", 0x6E)
        if isinstance(tail, bool) or not isinstance(tail, int) or not 0 <= tail <= 0xFF:
            raise ValidationError("errors.codec.tail", "Tail byte must be between 0 and 255")
        self._tail_byte = tail

    def match(self, temperature_c: float, *, activate: bool = False) -> tuple[float, bytes] | None:
        rounded = round(temperature_c)
        if rounded < 0 or rounded > 37:
            return None
        base = 0x40 if activate else 0xC0
        return float(rounded), encode_midea_frame(0xBA, base + rounded, self._tail_byte)

    def frame_for(self, temperature_c: float) -> bytes | None:
        found = self.match(temperature_c, activate=False)
        return None if found is None else found[1]

    def activation_frame_for(self, temperature_c: float) -> bytes | None:
        found = self.match(temperature_c, activate=True)
        return None if found is None else found[1]


class LookupTableCodec:
    """Pick the learned frame whose temperature is nearest, inside a tolerance."""

    def __init__(self, config: Mapping[str, object]) -> None:
        tolerance = config.get("tolerance_c", 0.5)
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or tolerance < 0:
            raise ValidationError("errors.codec.tolerance", "Tolerance must be a positive number")
        rows = config.get("rows", [])
        if not isinstance(rows, list) or not rows:
            raise ValidationError("errors.codec.rows", "A lookup table needs at least one row")
        parsed: list[tuple[float, bytes]] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValidationError("errors.codec.rows", "A lookup row must be an object")
            temperature = row.get("temperature_c")
            frame_hex = row.get("frame_hex")
            if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
                raise ValidationError("errors.codec.rows", "A lookup row needs a temperature")
            if not isinstance(frame_hex, str):
                raise ValidationError("errors.codec.rows", "A lookup row needs a frame")
            try:
                frame = frame_from_hex(frame_hex)
            except IrFrameError as err:
                raise ValidationError("errors.codec.rows", "A lookup frame is invalid") from err
            parsed.append((float(temperature), frame))
        self._tolerance = float(tolerance)
        self._rows = parsed

    def match(self, temperature_c: float) -> tuple[float, bytes] | None:
        best_distance: float | None = None
        best: tuple[float, bytes] | None = None
        for temperature, frame in self._rows:
            distance = abs(temperature - temperature_c)
            if best_distance is None or distance < best_distance:
                best_distance = distance
                best = (temperature, frame)
        if best is None or best_distance is None or best_distance > self._tolerance:
            return None
        return best

    def frame_for(self, temperature_c: float) -> bytes | None:
        found = self.match(temperature_c)
        return None if found is None else found[1]


class SyntheticProtocolCodec:
    """Build a temperature frame from scale, offset, and a sum checksum.

    This is a stand-in for tests and captured analysis. It is not a brand protocol.
    """

    def __init__(self, config: Mapping[str, object]) -> None:
        scale = config.get("scale", 1)
        offset = config.get("offset", 0)
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or scale == 0:
            raise ValidationError("errors.codec.scale", "Scale must be a non-zero number")
        if isinstance(offset, bool) or not isinstance(offset, (int, float)):
            raise ValidationError("errors.codec.offset", "Offset must be a number")
        self._scale = float(scale)
        self._offset = float(offset)

    def frame_for(self, temperature_c: float) -> bytes | None:
        raw = round((temperature_c + self._offset) * self._scale)
        if raw < 0 or raw > 255:
            return None
        checksum = (raw + round(self._offset)) & 0xFF
        return encode_pulses([1000 + raw * 100, 400, 1000 + checksum * 100, 400])


def codec_for(record: Codec) -> LookupTableCodec | MideaFollowMeCodec | SyntheticProtocolCodec:
    if record.type == "lookup_table":
        return LookupTableCodec(record.config)
    if record.config.get("protocol") == "midea_follow_me":
        return MideaFollowMeCodec(record.config)
    return SyntheticProtocolCodec(record.config)
