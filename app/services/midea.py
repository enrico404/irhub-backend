"""Midea frame editing shared by the Follow Me codec and the routine steps."""

from collections.abc import Sequence

from app.ir.frames import IrFrameError, decode_pulses, encode_pulses

_TEMP_NIBBLE = {
    17: 0x0,
    18: 0x1,
    19: 0x3,
    20: 0x2,
    21: 0x6,
    22: 0x7,
    23: 0x5,
    24: 0x4,
    25: 0xC,
    26: 0xD,
    27: 0x9,
    28: 0x8,
    29: 0xA,
    30: 0xB,
}
# The reverse map, so a saved frame can be read back as the temperature it carries.
NIBBLE_TEMP: dict[int, int] = {nibble: temp for temp, nibble in _TEMP_NIBBLE.items()}
_LEAD = 0xB2
_BIT_LENGTH = 48
_HEADER_US = 2000
_GAP_US = 3000


def midea_bytes(frame: bytes, lead: int | None = None) -> list[int] | None:
    """Return the six Midea command bytes of a frame, or None when it is not Midea."""
    try:
        pulses = decode_pulses(frame)
    except IrFrameError:
        return None
    bits: list[int] = []
    for index in range(0, len(pulses) - 1, 2):
        mark, space = pulses[index], pulses[index + 1]
        if mark > _HEADER_US or space > _GAP_US:
            continue
        bits.append(1 if space > mark * 2 else 0)
        if len(bits) == _BIT_LENGTH:
            break
    if len(bits) < _BIT_LENGTH:
        return None
    values = [
        sum(bits[start + offset] << (7 - offset) for offset in range(8))
        for start in range(0, _BIT_LENGTH, 8)
    ]
    expected_lead = _LEAD if lead is None else lead
    complements = (
        values[0] == expected_lead
        and values[1] == ((~values[0]) & 0xFF)
        and values[3] == ((~values[2]) & 0xFF)
        and values[5] == ((~values[4]) & 0xFF)
    )
    return values if complements else None


def is_midea_active_frame(frame: bytes) -> bool:
    """Return True if frame is a standard Midea 0xB2 command that turns or keeps the AC on."""
    values = midea_bytes(frame)
    return values is not None and (values[2] & 0x0F) == 0x0F


def is_midea_follow_me_frame(frame: bytes) -> bool:
    """Return True if frame is a Midea 0xBA Follow Me command."""
    return midea_bytes(frame, lead=0xBA) is not None


# Fan speed lives in the high nibble of the third byte. Three is also the value the
# plain power-on frame carries, so "no fan byte" and "fan 3" look the same.
_FAN_NIBBLE = {"auto": 0xB, "1": 0x9, "2": 0x5, "3": 0x3}
_FAN_BIT_MASK = 0xF0


def midea_fan_level(frame: bytes) -> str | None:
    """Return the fan speed a Midea frame asks for, or None when it is not a B2 frame."""
    values = midea_bytes(frame)
    if values is None:
        return None
    nibble = (values[2] & _FAN_BIT_MASK) >> 4
    for level, expected in _FAN_NIBBLE.items():
        if nibble == expected:
            return level
    return None


def with_midea_fan(frame: bytes, fan_level: str) -> bytes:
    """Return the same command with another fan speed written into the third byte.

    Setting a temperature rewrites the frame it starts from, so that frame decides the
    fan too. Without this, the fan came from whichever learned button was newest.
    """
    nibble = _FAN_NIBBLE.get(fan_level)
    if nibble is None:
        raise IrFrameError("Unknown fan speed")
    values = midea_bytes(frame)
    if values is None:
        raise IrFrameError("The frame is not a Midea command")
    pulses = decode_pulses(frame)
    extracted = _extract(pulses)
    if extracted is None:
        raise IrFrameError("The frame is not a Midea command")
    bits, zero_us, one_us = extracted
    updated = [*values]
    updated[2] = (nibble << 4) | (updated[2] & 0x0F)
    updated[3] = (~updated[2]) & 0xFF
    desired = _bits_of(updated)
    if len(bits) >= 2 * _BIT_LENGTH:
        desired = [*desired, *desired]
    return encode_pulses(_replace(pulses, desired, zero_us, one_us))


def with_midea_temp(frame: bytes, temperature_c: int) -> bytes:
    """Return the same command with another target temperature.

    Raises IrFrameError when the frame is not Midea or the temperature has no nibble.
    """
    nibble = _TEMP_NIBBLE.get(int(temperature_c))
    if nibble is None:
        raise IrFrameError("Midea has no code for this temperature")
    values = midea_bytes(frame)
    if values is None:
        raise IrFrameError("The frame is not a Midea command")
    pulses = decode_pulses(frame)
    extracted = _extract(pulses)
    if extracted is None:
        raise IrFrameError("The frame is not a Midea command")
    bits, zero_us, one_us = extracted
    updated = [*values]
    updated[4] = (nibble << 4) | (updated[4] & 0x0F)
    updated[5] = (~updated[4]) & 0xFF
    desired = _bits_of(updated)
    if len(bits) >= 2 * _BIT_LENGTH:
        desired = [*desired, *desired]
    return encode_pulses(_replace(pulses, desired, zero_us, one_us))


def _extract(pulses: Sequence[int]) -> tuple[list[int], int, int] | None:
    bits: list[int] = []
    zeros: list[int] = []
    ones: list[int] = []
    for index in range(0, len(pulses) - 1, 2):
        mark, space = pulses[index], pulses[index + 1]
        if mark > _HEADER_US or space > _GAP_US:
            continue
        if space > mark * 2:
            bits.append(1)
            ones.append(space)
        else:
            bits.append(0)
            zeros.append(space)
    if len(bits) < _BIT_LENGTH:
        return None
    return bits, _middle(zeros, 560), _middle(ones, 1680)


def _replace(pulses: Sequence[int], bits: Sequence[int], zero_us: int, one_us: int) -> list[int]:
    next_pulses = list(pulses)
    cursor = 0
    for index in range(0, len(next_pulses) - 1, 2):
        if cursor >= len(bits):
            break
        mark, space = next_pulses[index], next_pulses[index + 1]
        if mark > _HEADER_US or space > _GAP_US:
            continue
        next_pulses[index + 1] = one_us if bits[cursor] else zero_us
        cursor += 1
    return next_pulses


def _bits_of(values: Sequence[int]) -> list[int]:
    bits: list[int] = []
    for value in values:
        for shift in range(7, -1, -1):
            bits.append((value >> shift) & 1)
    return bits


def _middle(values: list[int], fallback: int) -> int:
    if not values:
        return fallback
    ordered = sorted(values)
    return ordered[len(ordered) // 2]
