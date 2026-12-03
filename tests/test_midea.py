import pytest

from app.ir.frames import IrFrameError, encode_pulses
from app.services.midea import (
    is_midea_active_frame,
    is_midea_follow_me_frame,
    midea_bytes,
    with_midea_temp,
)

_ZERO_US = (560, 595)
_ONE_US = (560, 1710)
_HEADER_US = (4500, 4500)
_GAP_US = (560, 5490)
_END_US = (560, 109460)


def _frame(lead: int, middle: int, tail: int, *, on: bool = True) -> bytes:
    values = (lead, (~lead) & 0xFF, middle, (~middle) & 0xFF, tail, (~tail) & 0xFF)
    bits = [(value >> shift) & 1 for value in values for shift in range(7, -1, -1)]
    pulses: list[int] = []
    for copy in range(2):
        pulses.extend(_HEADER_US)
        for bit in bits:
            pulses.extend(_ONE_US if bit else _ZERO_US)
        pulses.extend(_GAP_US if copy == 0 else _END_US)
    return encode_pulses(pulses)


def _command(temperature_c: int, *, tail: int = 0x0C) -> bytes:
    """A Midea 0xB2 command in cool mode with the given target temperature."""
    nibble = {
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
    }[temperature_c]
    middle = 0x3F | 0xC0
    temperature_byte = (nibble << 4) | tail
    return _frame(0xB2, middle, temperature_byte)


def test_reads_the_temperature_from_a_midea_command() -> None:
    values = midea_bytes(_command(22))

    assert values is not None
    assert values[0] == 0xB2
    assert values[4] >> 4 == 0x7


def test_changes_only_the_temperature_and_its_complement() -> None:
    original = _command(22)
    changed = with_midea_temp(original, 24)

    before = midea_bytes(original)
    after = midea_bytes(changed)
    assert before is not None
    assert after is not None
    assert after[4] >> 4 == 0x4
    assert after[5] == (~after[4]) & 0xFF
    assert after[:4] == before[:4]


def test_a_command_that_is_not_midea_is_refused() -> None:
    with pytest.raises(IrFrameError):
        with_midea_temp(encode_pulses([900, 450, 900, 450]), 22)


def test_a_temperature_without_a_nibble_is_refused() -> None:
    with pytest.raises(IrFrameError):
        with_midea_temp(_command(22), 31)


def test_tells_an_active_command_from_a_follow_me_signal() -> None:
    assert is_midea_active_frame(_command(22)) is True
    assert is_midea_follow_me_frame(_command(22)) is False

    follow = _frame(0xBA, 0x3F, 0x40 + 22)
    assert is_midea_follow_me_frame(follow) is True
    assert is_midea_active_frame(follow) is False
