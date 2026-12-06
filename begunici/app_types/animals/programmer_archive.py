import re
from dataclasses import dataclass

from .scanner_service import RfidConversionError, digital_chip_to_rshn, rshn_to_digital_chip


MAX_WORD = 0xFFFFFFFF
FDX_DATA_BYTES = 13
NATIONAL_ID_BITS = 38


class FdxRangeError(RfidConversionError):
    def __init__(self, rshn_tag=""):
        self.rshn_tag = rshn_tag
        message = (
            "РСХН верен, но рассчитанный код не помещается в поле FDX-B."
            if rshn_tag else "Цифровой код выходит за диапазон FDX-B."
        )
        super().__init__(message)


@dataclass(frozen=True)
class ProgrammerCode:
    digital_id: str
    rshn_tag: str = ""


def programmer_code(value):
    value = value.strip()
    if not (value.isascii() and value.isdecimal()):
        result = rshn_to_digital_chip(value)
        if int(result.digital_id[3:]) >= 2**NATIONAL_ID_BITS:
            raise FdxRangeError(result.rshn_tag)
        return ProgrammerCode(result.digital_id, result.rshn_tag)
    if not re.fullmatch(r"[0-9]{15}", value):
        raise RfidConversionError("Введите 15-значный код FDX-B.")
    if int(value[3:]) >= 2**NATIONAL_ID_BITS:
        raise FdxRangeError()
    try:
        result = digital_chip_to_rshn(value, from_right=True)
    except RfidConversionError:
        return ProgrammerCode(value)
    return ProgrammerCode(value, result.rshn_tag if not result.warning else "")


def is_memory_word(value):
    return type(value) is int and 0 <= value <= MAX_WORD


def valid_snapshot(words):
    return isinstance(words, list) and len(words) == 4 and all(map(is_memory_word, words))


def _fdx_crc(data):
    crc = 0
    for octet in data:
        crc ^= octet
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc


def _fdx_payload(words):
    frame = sum(word << (32 * index) for index, word in enumerate(words))
    if frame & 0x7FF != 0x400:
        return None

    payload = bytearray()
    for index in range(FDX_DATA_BYTES):
        octet = (frame >> (11 + 9 * index)) & 0x1FF
        if not octet & 0x100:
            return None
        payload.append(octet & 0xFF)

    if _fdx_crc(payload[:8]) != int.from_bytes(payload[8:10], "little"):
        return None
    return payload


def fdx_memory_code(words):
    payload = _fdx_payload(words)
    if payload is None:
        return ProgrammerCode("")
    identifier = int.from_bytes(payload[:6], "little")
    country, national = identifier >> NATIONAL_ID_BITS, identifier & ((1 << NATIONAL_ID_BITS) - 1)
    if country > 999:
        return ProgrammerCode("")
    return programmer_code(f"{country:03d}{national:012d}")


def fdx_memory_for_code(code, original_words):
    payload = _fdx_payload(original_words)
    if payload is None:
        payload = bytearray(b"\x00" * FDX_DATA_BYTES)
        payload[7] = 0x80  # Animal identification flag on a blank tag.
    identifier = (int(code[:3]) << NATIONAL_ID_BITS) | int(code[3:])
    payload[:6] = identifier.to_bytes(6, "little")
    payload[8:10] = _fdx_crc(payload[:8]).to_bytes(2, "little")

    frame = 0x400
    for index, octet in enumerate(payload):
        frame |= (0x100 | octet) << (11 + 9 * index)
    return [(frame >> (32 * index)) & MAX_WORD for index in range(4)]
