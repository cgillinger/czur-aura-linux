# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Shared fakes for the tests (no hardware)."""

JPEG_START = b"\xff\xd8\xff\xe1"
JPEG_END = b"\xff\xd9"


def make_still(size, fill=b"\x11"):
    """A fake still of exactly `size` bytes."""
    assert size >= 6
    return JPEG_START + fill * (size - 6) + JPEG_END


def preview(size=250_000):
    """A fake preview frame (plain JPEG, no EXIF marker)."""
    return b"\xff\xd8\xff\xe0" + b"\x22" * (size - 6) + JPEG_END


class FakeXU:
    """Stands in for ExtensionUnit; records calls."""

    def __init__(self):
        self.calls = []
        self._state = 0
        self._sizes = (0, 0)
        self.on_capture = None  # (page_size, laser_size) shown after capture()
        self.queue = []         # pedal scans waiting: list of (page, laser) sizes

    def state(self):
        return self._state

    def sizes(self):
        return self._sizes

    def capture(self):
        self.calls.append("capture")
        if self.on_capture:
            self._state, self._sizes = 2, self.on_capture

    def ack(self):
        self.calls.append("ack")
        self._state, self._sizes = 0, (0, 0)
        if self.queue:
            self._state, self._sizes = 2, self.queue.pop(0)

    def set_exposure(self, v):
        self.calls.append(("exposure", v))

    def ready(self):
        return True

    def model(self):
        return "ET14R"

    def show(self, sizes):
        self._state, self._sizes = 2, sizes


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.hook = None

    def monotonic(self):
        return self.t

    def sleep(self, dt):
        self.t += dt
        if self.hook:
            self.hook()


def real_jpeg(entropy=2000, exif=False, thumbnail=True, tail=b""):
    """A structurally valid fake JPEG (the marker walk accepts it, no decoder needed).

    With exif=True it starts with an APP1 segment (like a still); the segment
    holds an embedded thumbnail with its own SOI/EOI unless thumbnail=False.
    The entropy data contains stuffed FF 00 bytes and a restart marker.
    """
    def seg(marker, payload):
        return b"\xff" + bytes([marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

    out = b"\xff\xd8"
    if exif:
        thumb = b"\xff\xd8\xff\xe0" + b"\x00\x04JF" + b"\xff\xd9" if thumbnail else b""
        out += seg(0xE1, b"Exif\x00\x00" + thumb)
    else:
        out += seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    out += seg(0xDB, b"\x00" + b"\x10" * 64)
    out += seg(0xDA, b"\x01\x01\x00\x00\x3f\x00")
    body = (b"\x12\xff\x00\x34" * (entropy // 4)) + b"\xff\xd0" + b"\x56\x78"
    return out + body + b"\xff\xd9" + tail


def sof_jpeg(width, height, entropy=2000):
    """A structurally valid fake JPEG with a real SOF0 header (so its dimensions can be parsed)."""
    def seg(marker, payload):
        return b"\xff" + bytes([marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

    sof = b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    out = b"\xff\xd8" + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    out += seg(0xDB, b"\x00" + b"\x10" * 64) + seg(0xC0, sof) + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00")
    return out + b"\x12\xff\x00\x34" * (entropy // 4) + b"\xff\xd0\x56\x78" + b"\xff\xd9"
