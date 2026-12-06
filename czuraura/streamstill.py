# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Scanners that need no vendor commands: the "stream-still" family (CZUR 04fc:6333, e.g. ET26 Pro).

EXPERIMENTAL. Verified on one ET26 Pro only. No XU (vendor) command is ever sent.

How such a scanner behaves (measured, see README):

* A plain UVC MJPEG stream at the preview size (1536x1152, about 15 fps) runs all the time.
* A press on the pedal inserts ONE frame of the full size (7936x5952, about 2 MB) into
  that same stream. A still is therefore a JPEG whose SOF dimensions are larger than the
  preview size; nothing else (byte size, EXIF, input events) is used.
* A software capture works by stopping the preview, opening the largest MJPEG size, dropping two
  frames and keeping the third, then going back to the preview.

Not available: the laser picture, curvature data, exposure control, any acknowledgement.

Usage::

    with StreamStillScanner("/dev/video4") as sc:
        for ev in sc.events():                  # blocking; or sc.preview()
            if ev.kind == "still":
                save(ev.data)

or from a service: ``sc.start()``, then ``latest_preview()``, ``peek_still()`` / ``drop_still()``,
``take_still()`` and ``check()`` from any thread.

A pedal press while ``take_still`` is running is lost (the preview is stopped meanwhile).
"""

import collections
import dataclasses
import errno
import os
import threading
import time

from .errors import CzurError, DeviceGone, ScanIncomplete, StreamLost
from .models import USB_VENDOR, model_for, stream_still_products
from .stills import iter_jpegs, jpeg_size
from .uvcdesc import inspect_node
from .v4l2 import MjpegCapture

SOI = b"\xff\xd8"
_GONE_ERRNOS = (errno.ENODEV, errno.ENXIO, errno.EIO, errno.EPIPE, errno.EBADF)


@dataclasses.dataclass(frozen=True)
class StreamEvent:
    """Something found in the stream.

    kind: "preview" (a complete preview JPEG), "still" (a complete JPEG larger than the preview)
    or "bad_still" (a larger frame that arrived cut off or corrupt: a press whose picture is lost;
    `data` then holds whatever arrived).
    timestamp is the monotonic clock when the buffer was received; sequence counts buffers.
    """
    kind: str
    data: bytes
    width: int
    height: int
    timestamp: float
    sequence: int


def classify_buffer(buf, preview_size, timestamp=0.0, sequence=0):
    """The events in one stream buffer (pure). Checks SOI/EOI and parses SOF; the byte
    size is never used. A cut-off frame whose header says it is larger than the preview
    gives "bad_still"; a cut-off or unparsable small one gives nothing."""
    area = preview_size[0] * preview_size[1]
    events = []
    end_of_last = 0
    for start, end, _ in iter_jpegs(buf):
        end_of_last = end
        chunk = bytes(buf[start:end])
        wh = jpeg_size(chunk)
        if wh is None or wh[0] <= 0 or wh[1] <= 0:
            continue                       # a complete-looking JPEG without a readable SOF: not usable
        kind = "still" if wh[0] * wh[1] > area else "preview"
        events.append(StreamEvent(kind, chunk, wh[0], wh[1], timestamp, sequence))
    rest = buf[end_of_last:]
    soi = rest.find(SOI + b"\xff")
    if soi != -1:                          # a frame was started but not finished
        part = bytes(rest[soi:])
        wh = jpeg_size(part)
        if wh is not None and wh[0] * wh[1] > area:
            events.append(StreamEvent("bad_still", part, wh[0], wh[1], timestamp, sequence))
    return events


class NodeSource:
    """MJPEG capture on its own freshly opened video node (closed again on stop)."""

    def __init__(self, node, width, height):
        self.node, self.width, self.height = node, width, height
        self._fd = None
        self._cap = None

    def start(self):
        self._fd = os.open(self.node, os.O_RDWR | os.O_NONBLOCK)
        try:
            self._cap = MjpegCapture(self._fd, self.width, self.height)
            self._cap.start()
        except BaseException:
            self.stop()
            raise

    def frames(self, should_stop):
        return self._cap.frames(should_stop)

    def stop(self):
        if self._cap is not None:
            self._cap.stop()
            self._cap = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def list_stream_scanners(**kw):
    """Video nodes of stream-still models (czuraura.device.list_devices limited to them)."""
    from .device import list_devices
    return list_devices(products=stream_still_products(), **kw)


class StreamStillScanner:
    """One stream-still scanner on the video node `node`. See the module docstring.

    `open_source(width, height)` can be injected (an object with start(), stop() and
    frames(should_stop)); the default opens `node` afresh for every size.
    `still_size` defaults to the largest MJPEG frame size in the USB descriptors.
    """

    SILENCE_LIMIT_S = 5.0     # no buffer for this long = the stream is dead
    STILL_QUEUE = 16
    START_TIMEOUT_S = 10.0

    def __init__(self, node=None, *, open_source=None, preview_size=None, still_size=None,
                 clock=time.monotonic, exists=os.path.exists, sysfs="/sys/class/video4linux"):
        self.node = node
        self._sysfs = sysfs
        model = None
        if node is not None and open_source is None:
            info = inspect_node(node, sysfs)
            model = model_for(info.product) if info.vendor == USB_VENDOR else None
            self._frames_listed = info.descriptors.mjpeg_frames if info.descriptors else ()
        else:
            self._frames_listed = ()
        self.model = model
        self.preview_size = tuple(preview_size or (model.preview if model else (1536, 1152)))
        self._still_size = tuple(still_size) if still_size else None
        self._open_source = open_source or (lambda w, h: NodeSource(self.node, w, h))
        self._clock = clock
        self._exists = exists
        self._lock = threading.Lock()           # guards the fields below (read by other threads)
        self._cmd = threading.Lock()            # one take_still / start / close at a time
        self._preview = None
        self._stills = collections.deque(maxlen=self.STILL_QUEUE)
        self._seq = 0
        self._last_frame_at = None
        self._started_at = None
        self._error = None
        self._ended = False
        self._in_still = False
        self._thread = None
        self._stop = threading.Event()
        self._opened = threading.Event()

    # ---- sizes
    @property
    def still_size(self):
        """The size a software capture uses: the given one, else the largest MJPEG size listed."""
        if self._still_size is None:
            frames = list(self._frames_listed)
            if not frames:
                raise CzurError("the largest MJPEG frame size is unknown (not in the USB descriptors)")
            self._still_size = max(frames, key=lambda wh: wh[0] * wh[1])
        return self._still_size

    # ---- the stream
    def events(self, should_stop=None):
        """Open the preview stream and yield StreamEvents until `should_stop()` is true (blocking).

        Every event is also recorded (latest preview, still queue). Do not call this while
        start() is running: both would open the stream."""
        should_stop = should_stop or (lambda: False)
        src = self._open_source(*self.preview_size)
        src.start()
        with self._lock:
            self._started_at = self._clock()
            self._last_frame_at = None
            self._ended = False
            self._error = None
        self._opened.set()
        try:
            for buf in src.frames(should_stop):
                now = self._clock()
                with self._lock:
                    self._seq += 1
                    seq = self._seq
                    self._last_frame_at = now
                for ev in classify_buffer(buf, self.preview_size, now, seq):
                    with self._lock:
                        if ev.kind == "preview":
                            self._preview = ev
                        else:
                            self._stills.append(ev)
                    yield ev
        finally:
            src.stop()

    def preview(self, should_stop=None):
        """Yield the preview JPEGs (bytes). Stills are recorded for peek_still(), not yielded."""
        for ev in self.events(should_stop):
            if ev.kind == "preview":
                yield ev.data

    def start(self):
        """Run the preview stream in a background thread. Raises what opening it raised
        (DeviceBusy, PermissionError, ...)."""
        with self._cmd:
            self._start_thread()

    def _start_thread(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop = threading.Event()
        self._opened = threading.Event()
        self._error = None
        stop, opened = self._stop, self._opened
        failed = []

        def run():
            try:
                for _ in self.events(stop.is_set):
                    pass
                if not stop.is_set():
                    self._ended = True
            except BaseException as exc:
                failed.append(exc)
                self._error = exc
                opened.set()

        self._thread = threading.Thread(target=run, daemon=True, name="streamstill")
        self._thread.start()
        if not opened.wait(self.START_TIMEOUT_S):
            self._stop.set()
            raise StreamLost("the stream did not open", "silent")
        if failed:
            self._thread.join(timeout=5)
            self._thread = None
            raise failed[0]

    def _pause(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def close(self):
        with self._cmd:
            self._pause()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.close()

    # ---- what the stream has delivered
    def latest_preview(self):
        """The newest preview StreamEvent, or None."""
        with self._lock:
            return self._preview

    def peek_still(self):
        """The oldest detected still (or bad_still) event that was not dropped yet, or None."""
        with self._lock:
            return self._stills[0] if self._stills else None

    def drop_still(self):
        """Forget the oldest still event (call after it was saved)."""
        with self._lock:
            if self._stills:
                self._stills.popleft()

    @property
    def last_frame_at(self):
        return self._last_frame_at

    # ---- health
    def device_present(self):
        if not self.node:
            return None
        return bool(self._exists(self.node))

    def check(self, max_silence=None):
        """Raise StreamLost / DeviceGone when the stream is dead. Never reports silence
        while a software capture (take_still) has the preview stopped."""
        if self._in_still:
            return
        limit = self.SILENCE_LIMIT_S if max_silence is None else max_silence
        if self._thread is None and not self._ended and self._error is None:
            return                          # not started
        if self.device_present() is False:
            raise DeviceGone() from self._error
        err = self._error
        if err is not None:
            if isinstance(err, OSError) and err.errno in _GONE_ERRNOS:
                raise DeviceGone() from err
            raise StreamLost(f"the video stream failed: {err}", "error") from err
        if self._ended or (self._thread is not None and not self._thread.is_alive()):
            raise StreamLost("the video stream ended", "ended")
        since = self._last_frame_at if self._last_frame_at is not None else self._started_at
        if since is not None and self._clock() - since > limit:
            raise StreamLost(f"no video frame for {self._clock() - since:.1f} s", "silent")

    # ---- software capture
    def take_still(self, discard=2, timeout=20.0, max_tries=8):
        """Stop the preview, open the largest MJPEG size, drop `discard` frames and return the
        next complete one as a "still" StreamEvent; then go back to the preview (also on failure).

        Raises ScanIncomplete when no complete frame came within `timeout` s / `max_tries` frames.
        A pedal press during this call is lost."""
        size = self.still_size
        with self._cmd:
            was_running = self._thread is not None
            self._pause()
            self._in_still = True
            try:
                src = self._open_source(*size)
                src.start()
                try:
                    deadline = self._clock() + timeout
                    seen = 0
                    for buf in src.frames(lambda: self._clock() >= deadline):
                        seen += 1
                        if seen <= discard:
                            continue
                        for start, end, _ in iter_jpegs(buf):
                            chunk = bytes(buf[start:end])
                            wh = jpeg_size(chunk)
                            if wh is not None and wh[0] > 0 and wh[1] > 0:
                                return StreamEvent("still", chunk, wh[0], wh[1], self._clock(), seen)
                        if seen >= discard + max_tries:
                            break
                    raise ScanIncomplete("no complete full-size frame arrived")
                finally:
                    src.stop()
            finally:
                self._in_still = False
                if was_running:
                    try:
                        self._start_thread()
                    except BaseException as exc:    # the caller's exception (if any) must not be hidden
                        self._error = exc
