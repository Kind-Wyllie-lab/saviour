"""tools/audiomoth_flash.py: the parts that don't need a unit."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import audiomoth_flash as af  # noqa: E402


def test_crc16_xmodem_check_value():
    assert af.crc16_xmodem(b"123456789") == 0x31C3


def _image(n=1000):
    return (0x20007FF0).to_bytes(4, "little") + bytes(range(256)) * (n // 256) + b"x" * (n % 256)


def test_firmware_crc_equals_the_flash_apps_bitwise_version():
    """The app's own expected-CRC loop, transcribed: bits of the 0xFF-padded
    240 KB image fed through updateCRC, then 16 zero bits."""
    img = _image(3000)

    def update(crc, bit):
        xor = crc >> 15
        out = (crc << 1) & 0xFFFF
        if bit:
            out = (out + 1) & 0xFFFF
        if xor:
            out ^= 0x1021
        return out
    crc = 0
    for i in range(af.TOTAL_FLASH):
        b = img[i] if i < len(img) else 0xFF
        for j in (0x80, 0x40, 0x20, 0x10, 0x08, 0x04, 0x02, 0x01):
            crc = update(crc, b & j)
    for _ in range(16):
        crc = update(crc, 0)
    assert af.firmware_crc(img) == f"{crc:04X}"


def test_xmodem_blocks_framing():
    img = _image(300)
    blocks = af.xmodem_blocks(img)
    assert len(blocks) == 3
    for n, b in enumerate(blocks, 1):
        assert len(b) == 3 + 128 + 2
        assert b[0] == af.SOH and b[1] == n and b[2] == 0xFF - n
        assert int.from_bytes(b[-2:], "big") == af.crc16_xmodem(b[3:-2])
    tail = len(img) - 256                                     # bytes in block 3
    assert blocks[-1][3 + tail:3 + 128] == bytes([0xFF]) * (128 - tail)
    assert b"".join(x[3:-2] for x in blocks)[:len(img)] == img


def test_block_numbers_wrap():
    blocks = af.xmodem_blocks(_image(300 * 128))
    assert blocks[255][1:3] == bytes([0, 0xFF])               # block 256


@pytest.mark.parametrize("img", [b"", b"\x00\x00\x00\x00" + b"x" * 10,
                                 _image(af.MAX_FIRMWARE + 1)])
def test_check_image_rejects(img):
    with pytest.raises(ValueError):
        af.check_image(img)


def test_check_image_accepts_a_firmware():
    af.check_image(_image(53872))
