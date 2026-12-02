import inspect

import pytest
from broadlink.remote import data_to_pulses, pulses_to_data

from app.ir.frames import (
    TICK_US,
    IrFrameError,
    decode_pulses,
    encode_pulses,
    frame_from_hex,
    frame_to_hex,
)


def _quantized(pulse: int) -> int:
    return int(int(pulse // TICK_US) * TICK_US)


def test_tick_matches_the_installed_broadlink_library() -> None:
    default = inspect.signature(pulses_to_data).parameters["tick"].default

    assert default == TICK_US


def test_round_trip_quantizes_to_the_broadlink_tick() -> None:
    pulses = [500, 1600, 560, 1690]

    packet = encode_pulses(pulses)

    assert decode_pulses(packet) == [_quantized(pulse) for pulse in pulses]


def test_encoding_quantized_pulses_again_can_lose_one_tick() -> None:
    """Flooring back to ticks is lossy. The installed library behaves the same way."""
    once = decode_pulses(encode_pulses([500]))
    twice = decode_pulses(encode_pulses(once))

    assert once == [_quantized(500)]
    assert twice[0] < once[0]
    assert encode_pulses(once) == pulses_to_data(once)


def test_encode_matches_installed_broadlink_for_a_known_vector() -> None:
    pulses = [9000, 4500, 560, 1690, 560, 560]

    packet = encode_pulses(pulses)

    assert packet == pulses_to_data(pulses)
    assert decode_pulses(packet) == data_to_pulses(packet)


def test_long_pulse_is_stored_with_a_zero_extension_byte() -> None:
    pulse = 10_000

    packet = encode_pulses([pulse])

    assert packet[4] == 0x00
    assert decode_pulses(packet) == [_quantized(pulse)]
    assert packet == pulses_to_data([pulse])


def test_empty_pulse_list_round_trips_to_a_header_only_frame() -> None:
    packet = encode_pulses([])

    assert packet == b"\x26\x00\x00\x00"
    assert decode_pulses(packet) == []


def test_empty_frame_is_rejected() -> None:
    with pytest.raises(IrFrameError):
        decode_pulses(b"")


def test_truncated_header_is_rejected() -> None:
    with pytest.raises(IrFrameError):
        decode_pulses(b"\x26\x00\x01")


def test_truncated_extension_is_rejected() -> None:
    packet = bytes([0x26, 0x00, 0x01, 0x00, 0x00])

    with pytest.raises(IrFrameError):
        decode_pulses(packet)


def test_negative_pulse_is_rejected() -> None:
    with pytest.raises(IrFrameError):
        encode_pulses([-1])


def test_pulse_beyond_the_packet_range_is_rejected() -> None:
    with pytest.raises(IrFrameError):
        encode_pulses([20_000_000])


def test_hex_round_trip() -> None:
    packet = encode_pulses([560, 1690])

    assert frame_from_hex(frame_to_hex(packet)) == packet


def test_hex_rejects_odd_length_and_non_hex_characters() -> None:
    with pytest.raises(IrFrameError):
        frame_from_hex("abc")
    with pytest.raises(IrFrameError):
        frame_from_hex("zz")
