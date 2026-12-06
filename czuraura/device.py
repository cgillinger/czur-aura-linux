# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Finding the scanner and scanning with it."""

import collections
import dataclasses
import errno
import os
import re
import threading
import time

from .errors import CzurError, DeviceGone, DeviceNotFound, ScanIncomplete, StreamLost
from .models import MODELS, USB_VENDOR, model_for
from .stills import Ring, find_still, last_preview_span
from .uvcdesc import inspect_node, resolve_unit_full
from .v4l2 import MjpegCapture, supports_mjpeg_capture
from .xu import ExtensionUnit

USB_PRODUCT = "1101"  # the Aura Pro; other models are in models.MODELS

# errno values of a read/ioctl on a video node whose device was unplugged.
_GONE_ERRNOS = (errno.ENODEV, errno.ENXIO, errno.EIO, errno.EPIPE, errno.EBADF)


@dataclasses.dataclass(frozen=True)
class Scan:
    page: bytes
    laser: bytes


@dataclasses.dataclass(frozen=True)
class Preview:
    """One live-view frame (a complete JPEG).

    timestamp is time.monotonic() (or the injected clock) when the buffer that
    held the frame was received; sequence counts received buffers, so a consumer
    can tell a new frame from one it already has.
    """
    data: bytes
    timestamp: float
    sequence: int


@dataclasses.dataclass(frozen=True)
class DeviceEntry:
    """One matching video node, as returned by list_devices()."""
    path: str        # /dev/videoN
    usb_path: str    # sysfs bus path such as "1-3.2"; tells two equal scanners apart
    vendor_id: str = USB_VENDOR
    product_id: str = USB_PRODUCT


@dataclasses.dataclass(frozen=True)
class StreamHealth:
    """Snapshot of the preview stream, see AuraPro.health()."""
    ok: bool
    reason: str | None       # None, "not_streaming", "error", "ended", "silent", "device_gone"
    frames: int              # buffers received so far
    last_frame_at: float | None
    silence: float | None    # seconds since the last frame (or since start if none came yet)
    device_present: bool | None  # None when the node path is unknown


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip().lower()
    except OSError:
        return None


def list_devices(sysfs="/sys/class/video4linux", dev="/dev", supports_mjpeg=None, products=None):
    """Every /dev/videoN node of a known model that can capture MJPEG, lowest number first.

    `products` limits the USB product ids (default: every model in models.MODELS).

    Reads sysfs only (plus one QUERYCAP/ENUM_FMT per candidate node, which does
    not stream or take the camera). Returns [] when nothing matches or sysfs is
    missing; it never raises for "not found".
    """
    supports_mjpeg = supports_mjpeg or supports_mjpeg_capture
    products = set(products) if products is not None else set(MODELS)
    try:
        names = os.listdir(sysfs)
    except OSError:
        return []

    def index(name):
        m = re.fullmatch(r"video(\d+)", name)
        return int(m.group(1)) if m else None

    found = []
    for name in sorted((n for n in names if index(n) is not None), key=index):
        usb_dev = os.path.dirname(os.path.realpath(os.path.join(sysfs, name, "device")))
        product = _read(os.path.join(usb_dev, "idProduct"))
        if _read(os.path.join(usb_dev, "idVendor")) == USB_VENDOR and product in products:
            path = os.path.join(dev, name)
            if supports_mjpeg(path):
                found.append(DeviceEntry(path, os.path.basename(usb_dev), USB_VENDOR, product))
    return found


def find_device(sysfs="/sys/class/video4linux", dev="/dev", supports_mjpeg=None, products=None):
    """Return the first /dev/videoN node of a known model that can capture MJPEG."""
    devices = list_devices(sysfs, dev, supports_mjpeg, products)
    if not devices:
        raise DeviceNotFound()
    return devices[0].path


class AuraPro:
    """A CZUR Aura Pro (or, experimentally, another model in models.MODELS). Use as a context manager.

    The extension unit id is looked up by GUID in the USB descriptors (self.unit,
    self.unit_source = "guid" or "fallback", self.model).

    With stream=True the MJPEG stream runs in a background thread that feeds a
    ring of recent buffers (needed for scan() and pending()). With stream=False
    only the extension unit is used (enough for status()).

    With the stream running, latest_preview() returns the newest live-view frame
    and health()/check_stream() tell whether the stream is still alive. The tap
    keeps references to the last few buffers only; no frame is copied or
    decoded until a preview is asked for, and the ring for stills is unaffected.

    xu, frame_source (an object with start(), stop(), frames(should_stop)) and
    ring can be injected for tests; then no device is opened.
    """

    PREVIEW_BUFFERS = 4        # buffers kept for the preview tap
    # No buffer for this long = the stream is dead. Measured on an Aura Pro: the preview pauses
    # up to ~2.2 s while a still pair is transferred, so the limit must be well above that.
    SILENCE_LIMIT_S = 5.0

    def __init__(self, path=None, *, stream=True, xu=None, frame_source=None,
                 ring=None, clock=time.monotonic, sleep=time.sleep, poll=0.05,
                 exists=os.path.exists, xu_class=ExtensionUnit, sysfs="/sys/class/video4linux", size=None):
        self.path = path
        self.xu_class = xu_class
        self._sysfs = sysfs
        self.model = None
        self.unit = None
        self.unit_source = None
        self.declared = None
        self._size = size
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
        self._exists = exists
        self._tap_lock = threading.Lock()
        self._preview_lock = threading.Lock()
        self._recent = collections.deque(maxlen=self.PREVIEW_BUFFERS)  # (seq, time, buffer)
        self._spans = {}       # seq -> (start, end) or None, parse cache for _recent
        self._seq = 0
        self._last_frame_at = None
        self._started_at = None
        self._ended = False

    def __enter__(self):
        try:
            if self.xu is None:
                self.path = self.path or find_device()
                self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
                info = inspect_node(self.path, self._sysfs)
                self.model = model_for(info.product) if info.vendor == USB_VENDOR else None
                if self.model is not None and self.model.family != "xu":
                    raise CzurError(f"{self.model.name}: this model has no working vendor commands; "
                                    "use czuraura.streamstill.StreamStillScanner (no XU command is sent)")
                self.unit, self.unit_source, declared = resolve_unit_full(info, self.model)
                self.declared = declared
                self.xu = self.xu_class(self._fd, unit=self.unit, declared=declared)
                if self.stream and self._source is None:
                    if self._size is not None:
                        self._source = MjpegCapture(self._fd, *self._size)
                    elif self.model is not None:
                        self._source = MjpegCapture(self._fd, *self.model.preview)
                    else:
                        self._source = MjpegCapture(self._fd)
            if self.stream and self._source is not None:
                self._source.start()
                self._started_at = self._clock()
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
                self._tap(buf)
            if not self._stop.is_set():
                self._ended = True  # the source stopped by itself; see health()
        except BaseException as exc:  # surfaced to the caller of scan()/pending()
            self._error = exc

    def _check_stream(self):
        if self._error is not None:
            raise self._error

    # Preview tap and stream health.

    def _tap(self, buf):
        now = self._clock()
        with self._tap_lock:
            self._seq += 1
            self._last_frame_at = now
            self._recent.append((self._seq, now, buf))

    def latest_preview(self):
        """The newest complete live-view JPEG as bytes, or None if none has arrived."""
        frame = self.latest_preview_frame()
        return frame.data if frame is not None else None

    def latest_preview_frame(self):
        """The newest complete live-view frame as a Preview, or None.

        Stills (JPEGs that start with an EXIF segment) are never returned. A
        buffer may hold several merged frames; the last complete one wins, and
        if the newest buffers hold only a still or a cut-off frame the one
        before is used (its timestamp says how old it is).
        """
        with self._tap_lock:
            recent = list(self._recent)
        with self._preview_lock:
            for seq, stamp, buf in reversed(recent):
                if seq not in self._spans:
                    self._spans[seq] = last_preview_span(buf)
                span = self._spans[seq]
                if span is not None:
                    for old in [k for k in self._spans if k < recent[0][0]]:
                        del self._spans[old]
                    start, end = span
                    data = buf if (start, end) == (0, len(buf)) else bytes(buf[start:end])
                    return Preview(data, stamp, seq)
        return None

    @property
    def last_frame_at(self):
        """Clock time of the last buffer from the stream, or None before the first."""
        return self._last_frame_at

    def device_present(self):
        """Whether the video node still exists. None when the node path is unknown."""
        if not self.path:
            return None
        return bool(self._exists(self.path))

    def health(self, max_silence=None):
        """A snapshot of the preview stream; it never raises."""
        limit = self.SILENCE_LIMIT_S if max_silence is None else max_silence
        now = self._clock()
        present = self.device_present()
        since = self._last_frame_at if self._last_frame_at is not None else self._started_at
        silence = None if since is None else max(0.0, now - since)
        alive = self._thread is not None and self._thread.is_alive()
        if self._thread is None and not self._ended and self._error is None:
            reason = "not_streaming"
        elif present is False:
            reason = "device_gone"
        elif self._error is not None:
            reason = ("device_gone" if isinstance(self._error, OSError)
                      and self._error.errno in _GONE_ERRNOS else "error")
        elif self._ended or (self._thread is not None and not alive):
            reason = "ended"
        elif silence is not None and silence > limit:
            reason = "silent"
        else:
            reason = None
        return StreamHealth(reason is None, reason, self._seq, self._last_frame_at,
                            silence, present)

    def check_stream(self, max_silence=None):
        """Raise StreamLost (DeviceGone when the scanner left the bus) if the
        stream is dead, so an unplug is noticed within about max_silence seconds
        (default SILENCE_LIMIT_S) without waiting for the next scan. A device
        opened with stream=False has no stream and is never reported as dead."""
        if self.stream is False:
            return
        h = self.health(max_silence)
        if h.ok or h.reason == "not_streaming":
            return
        if h.reason == "device_gone":
            raise DeviceGone() from self._error
        if h.reason == "error":
            raise StreamLost(f"the video stream failed: {self._error}", "error") from self._error
        if h.reason == "ended":
            raise StreamLost("the video stream ended", "ended")
        raise StreamLost(f"no video frame for {h.silence:.1f} s", "silent")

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
