# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Finding still images inside the MJPEG stream (pure functions, no I/O).

The scanner delivers a scan as two JPEGs with an EXIF (APP1) header inside the
preview stream. A still can share a buffer with preview data, so it is located
by its exact size (from XU selector 0x0b): it starts with FF D8 FF E1 at some
offset o and has FF D9 at o + size - 2.
"""

import collections
import threading

STILL_START = b"\xff\xd8\xff\xe1"
JPEG_END = b"\xff\xd9"
MIN_STILL_BUFFER = 200_000


def find_still(buffers, size):
    """Return the still of exactly `size` bytes, or None.

    `buffers` is a sequence ordered oldest to newest; the newest is searched
    first. A still that is cut off (split over buffers) is not found.
    """
    if size < len(STILL_START) + len(JPEG_END):
        return None
    for buf in reversed(list(buffers)):
        pos = buf.rfind(STILL_START)
        while pos != -1:
            end = pos + size
            if end <= len(buf) and buf[end - 2:end] == JPEG_END:
                return bytes(buf[pos:end])
            pos = buf.rfind(STILL_START, 0, pos)
    return None


class Ring:
    """Thread-safe ring of the last `maxlen` buffers larger than `min_size`."""

    def __init__(self, maxlen=12, min_size=MIN_STILL_BUFFER):
        self._min_size = min_size
        self._buffers = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, buf):
        if len(buf) > self._min_size:
            with self._lock:
                self._buffers.append(buf)

    def snapshot(self):
        with self._lock:
            return list(self._buffers)

    def clear(self):
        with self._lock:
            self._buffers.clear()

    def __len__(self):
        return len(self._buffers)
