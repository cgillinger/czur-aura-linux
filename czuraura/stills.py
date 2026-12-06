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


SOI = b"\xff\xd8\xff"


def jpeg_end(buf, start):
    """Offset just after the EOI of the JPEG that starts at `start`, or None.

    Walks the marker structure instead of searching for FF D9, so an embedded
    EXIF thumbnail (it has its own SOI and EOI inside the APP1 segment) cannot
    end a frame early. None means the data is cut off or not a JPEG.
    """
    n = len(buf)
    i = start + 2
    while True:
        if i + 2 > n or buf[i] != 0xFF:
            return None
        marker = buf[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == 0xD9:
            return i + 2
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # no length field
            i += 2
            continue
        if i + 4 > n:
            return None
        length = (buf[i + 2] << 8) | buf[i + 3]
        if length < 2:
            return None
        i += 2 + length
        if marker == 0xDA:  # start of scan: entropy-coded data up to the next real marker
            while True:
                j = buf.find(b"\xff", i)
                if j == -1 or j + 1 >= n:
                    return None
                nxt = buf[j + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:  # stuffed byte, restart marker
                    i = j + 2
                elif nxt == 0xFF:
                    i = j + 1
                else:
                    i = j
                    break


def jpeg_size(data):
    """(width, height) from the first SOF marker of a JPEG, or None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return (int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big"))
        if length < 2:
            return None
        i += 2 + length
    return None


def iter_jpegs(buf):
    """Yield (start, end, is_exif_still) for every complete JPEG in `buf`.

    A frame cut off at the end of the buffer is not yielded. Stills are
    recognised by an APP1 (EXIF) segment right after the SOI, like find_still.
    """
    pos = 0
    while True:
        start = buf.find(SOI, pos)
        if start == -1 or start + 4 > len(buf):
            return
        end = jpeg_end(buf, start)
        if end is None:
            return
        yield start, end, buf[start + 3] == 0xE1
        pos = end


def last_preview_span(buf):
    """(start, end) of the last complete non-still JPEG in `buf`, or None."""
    span = None
    for start, end, exif in iter_jpegs(buf):
        if not exif:
            span = (start, end)
    return span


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
