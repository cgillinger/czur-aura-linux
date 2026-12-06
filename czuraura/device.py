# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Finding the scanner and scanning with it."""

import dataclasses
import os
import re
import threading
import time

from .errors import DeviceNotFound, ScanIncomplete
from .stills import Ring, find_still
from .v4l2 import MjpegCapture, supports_mjpeg_capture
from .xu import ExtensionUnit

USB_VENDOR = "04fc"
USB_PRODUCT = "1101"


@dataclasses.dataclass(frozen=True)
class Scan:
    page: bytes
    laser: bytes


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip().lower()
    except OSError:
        return None


def find_device(sysfs="/sys/class/video4linux", dev="/dev", supports_mjpeg=None):
    """Return the /dev/videoN node (04fc:1101) that can capture MJPEG."""
    supports_mjpeg = supports_mjpeg or supports_mjpeg_capture
    try:
        names = os.listdir(sysfs)
    except OSError:
        raise DeviceNotFound() from None

    def index(name):
        m = re.fullmatch(r"video(\d+)", name)
        return int(m.group(1)) if m else None

    for name in sorted((n for n in names if index(n) is not None), key=index):
        usb_dev = os.path.dirname(os.path.realpath(os.path.join(sysfs, name, "device")))
        if (_read(os.path.join(usb_dev, "idVendor")) == USB_VENDOR
                and _read(os.path.join(usb_dev, "idProduct")) == USB_PRODUCT):
            path = os.path.join(dev, name)
            if supports_mjpeg(path):
                return path
    raise DeviceNotFound()


class AuraPro:
    """A CZUR Aura Pro. Use as a context manager.

    With stream=True the MJPEG stream runs in a background thread that feeds a
    ring of recent buffers (needed for scan() and pending()). With stream=False
    only the extension unit is used (enough for status()).

    xu, frame_source (an object with start(), stop(), frames(should_stop)) and
    ring can be injected for tests; then no device is opened.
    """

    def __init__(self, path=None, *, stream=True, xu=None, frame_source=None,
                 ring=None, clock=time.monotonic, sleep=time.sleep, poll=0.05):
        self.path = path
        self.stream = stream
        self.xu = xu
        self._source = frame_source
        self.ring = ring if ring is not None else Ring()
        self._clock = clock
        self._sleep = sleep
        self._poll = poll
        self._fd = None
        self._stop = threading.Event()
        self._thread = None
        self._error = None

    def __enter__(self):
        try:
            if self.xu is None:
                self.path = self.path or find_device()
                self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
                self.xu = ExtensionUnit(self._fd)
                if self.stream and self._source is None:
                    self._source = MjpegCapture(self._fd)
            if self.stream and self._source is not None:
                self._source.start()
                self._thread = threading.Thread(target=self._pump, daemon=True)
                self._thread.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc_info):
        self.close()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._source is not None:
            self._source.stop()
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _pump(self):
        try:
            for buf in self._source.frames(self._stop.is_set):
                self.ring.add(buf)
        except BaseException as exc:  # surfaced to the caller of scan()/pending()
            self._error = exc

    def _check_stream(self):
        if self._error is not None:
            raise self._error

    # Commands.

    def status(self):
        return {
            "device": self.path,
            "ready": self.xu.ready(),
            "state": self.xu.state(),
            "sizes": self.xu.sizes(),
            "model": self.xu.model(),
        }

    # Measured on one Aura Pro: a new exposure needs about 3 s before a capture shows it
    # (an immediate capture still has most of the old brightness).
    EXPOSURE_SETTLE_S = 3.0

    def set_exposure(self, value, settle=EXPOSURE_SETTLE_S):
        """Set the exposure (0..4000, higher = darker) and wait until it has taken effect."""
        self.xu.set_exposure(value)
        if settle:
            self._sleep(settle)

    def _wait_sizes(self, timeout):
        deadline = self._clock() + timeout
        while True:
            sizes = self.xu.sizes()
            if all(sizes):
                return sizes
            if self._clock() >= deadline:
                return None
            self._sleep(self._poll)

    def _collect(self, sizes, timeout, before_ack):
        """Find both stills, then (and only then) acknowledge the pair."""
        deadline = self._clock() + timeout
        while True:
            buffers = self.ring.snapshot()
            page = find_still(buffers, sizes[0])
            laser = find_still(buffers, sizes[1])
            if page is not None and laser is not None:
                break
            self._check_stream()
            if self._clock() >= deadline:
                missing = [n for n, s in (("page", page), ("laser", laser)) if s is None]
                raise ScanIncomplete(f"{' and '.join(missing)} still not found in the stream")
            self._sleep(self._poll)
        scan = Scan(page, laser)
        if before_ack is not None:
            before_ack(scan)  # e.g. save to disk; if it raises, no ack
        self.xu.ack()
        self.ring.clear()
        return scan

    def scan(self, timeout=15, before_ack=None):
        """Capture a page + laser pair.

        The pair is acknowledged only after both stills were found (and
        before_ack, if given, returned). Raises ScanIncomplete without
        acknowledging otherwise; the scanner then re-sends the pair.
        """
        self.xu.capture()
        sizes = self._wait_sizes(timeout)
        if sizes is None:
            raise ScanIncomplete("the scanner reported no scan sizes")
        return self._collect(sizes, timeout, before_ack)

    def pending(self, timeout=15, before_ack=None):
        """Collect and acknowledge a scan already waiting in the scanner (pedal
        press or queue), or return None if there is none."""
        if self.xu.state() == 0:
            return None
        sizes = self.xu.sizes()
        if not all(sizes):
            return None
        return self._collect(sizes, timeout, before_ack)
