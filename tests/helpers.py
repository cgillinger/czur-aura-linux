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
