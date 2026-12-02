from collections.abc import Sequence

# Default tick of broadlink 0.19.0 pulses_to_data / data_to_pulses.
# The brief's "about 30.45 µs" is a different published approximation.
# Frames sent to the device must use the same unit as the installed library.
TICK_US = 32.84
_MAX_TICKS = 65535


class IrFrameError(ValueError):
    """Raised when a BroadLink frame or pulse sequence cannot be converted."""


def encode_pulses(pulses: Sequence[int]) -> bytes:
    """Encode microsecond durations into a canonical BroadLink IR packet."""
    result = bytearray(4)
    result[0] = 0x26
    for pulse in pulses:
        if pulse < 0:
            raise IrFrameError("Pulse duration cannot be negative")
        ticks = int(pulse // TICK_US)
        if ticks > _MAX_TICKS:
            raise IrFrameError("Pulse duration exceeds the BroadLink packet range")
        div, mod = divmod(ticks, 256)
        if div:
            result.append(0)
            result.append(div)
        result.append(mod)
    data_len = len(result) - 4
    result[2] = data_len & 0xFF
    result[3] = (data_len >> 8) & 0xFF
    return bytes(result)


def decode_pulses(data: bytes) -> list[int]:
    """Decode a BroadLink IR packet into microsecond durations."""
    if len(data) < 4:
        raise IrFrameError("BroadLink frame is truncated")
    pulses: list[int] = []
    index = 4
    end = min(256 * data[3] + data[2] + 4, len(data))
    while index < end:
        chunk = data[index]
        index += 1
        if chunk == 0:
            try:
                chunk = 256 * data[index] + data[index + 1]
            except IndexError as err:
                raise IrFrameError("BroadLink frame is truncated") from err
            index += 2
        pulses.append(int(chunk * TICK_US))
    return pulses


def frame_to_hex(packet: bytes) -> str:
    return packet.hex()


def frame_from_hex(value: str) -> bytes:
    stripped = "".join(value.split()).lower()
    if stripped.startswith("0x"):
        stripped = stripped[2:]
    if len(stripped) == 0 or len(stripped) % 2 != 0:
        raise IrFrameError("Frame hex must contain an even number of digits")
    try:
        return bytes.fromhex(stripped)
    except ValueError as err:
        raise IrFrameError("Frame hex contains non-hex characters") from err
