"""Header-only image size parsing for the TUI's kitty display path.

The TUI scales an image to cells using these dimensions; a wrong (0, 0) silently
downgrades the image to a text label, and wrong numbers place it at the wrong
size. Synthetic headers per format, plus the one real PNG we can rely on.
"""

import os
import struct
import unittest

from tau.tui.app import _image_size


def png(width, height):
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", width, height)


def jpeg(width, height, with_app0=True):
    seg = struct.pack(">BHH", 8, height, width) + b"\x01" + b"\x00" * 3
    sof = b"\xff\xc0" + struct.pack(">H", len(seg) + 2) + seg
    app0 = b""
    if with_app0:
        payload = b"JFIF\x00" + b"\x00" * 3
        app0 = b"\xff\xe0" + struct.pack(">H", len(payload) + 2) + payload
    return b"\xff\xd8" + app0 + sof


def gif(width, height):
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00" * 64


def webp_vp8x(width, height):
    body = b"\x00" + b"\x00" * 3 + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", len(chunk) + 4) + b"WEBP" + chunk


def webp_vp8(width, height):
    body = b"\x9d\x01\x2a" + struct.pack("<HH", width | 0x4000, height | 0x4000) + b"\x00" * 8
    chunk = b"VP8 " + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", len(chunk) + 4) + b"WEBP" + chunk


def webp_vp8l(width, height):
    bits = (width - 1) | ((height - 1) << 14)
    body = b"\x2f" + struct.pack("<I", bits)[:4]
    chunk = b"VP8L" + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", len(chunk) + 4) + b"WEBP" + chunk


class ImageSizeTest(unittest.TestCase):
    def test_png(self):
        self.assertEqual(_image_size(png(210, 47)), (210, 47))

    def test_jpeg_with_and_without_app0(self):
        self.assertEqual(_image_size(jpeg(640, 480)), (640, 480))
        self.assertEqual(_image_size(jpeg(640, 480, with_app0=False)), (640, 480))

    def test_gif(self):
        self.assertEqual(_image_size(gif(320, 200)), (320, 200))

    def test_webp_variants(self):
        self.assertEqual(_image_size(webp_vp8x(100, 50)), (100, 50))
        self.assertEqual(_image_size(webp_vp8(64, 32)), (64, 32))
        self.assertEqual(_image_size(webp_vp8l(17, 9)), (17, 9))

    def test_unknown_and_truncated_inputs(self):
        self.assertEqual(_image_size(b""), (0, 0))
        self.assertEqual(_image_size(b"not an image at all"), (0, 0))
        self.assertEqual(_image_size(b"\x89PNG\r\n\x1a\n\x00"), (0, 0))
        self.assertEqual(_image_size(b"\xff\xd8"), (0, 0))

    def test_real_png_on_disk(self):
        path = os.path.expanduser("~/Pictures/scopes_logo_210px.png")
        if not os.path.exists(path):
            self.skipTest("no sample image")
        with open(path, "rb") as handle:
            width, height = _image_size(handle.read())
        self.assertEqual(width, 210)


if __name__ == "__main__":
    unittest.main()