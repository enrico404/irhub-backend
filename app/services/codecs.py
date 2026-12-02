from collections.abc import Mapping

from app.domain.errors import ValidationError
from app.domain.records import Codec
from app.ir.frames import IrFrameError, encode_pulses, frame_from_hex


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

    def frame_for(self, temperature_c: float) -> bytes | None:
        best_distance: float | None = None
        best_frame: bytes | None = None
        for temperature, frame in self._rows:
            distance = abs(temperature - temperature_c)
            if best_distance is None or distance < best_distance:
                best_distance = distance
                best_frame = frame
        if best_distance is None or best_distance > self._tolerance:
            return None
        return best_frame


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


def codec_for(record: Codec) -> LookupTableCodec | SyntheticProtocolCodec:
    if record.type == "lookup_table":
        return LookupTableCodec(record.config)
    return SyntheticProtocolCodec(record.config)
