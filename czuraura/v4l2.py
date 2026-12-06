# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Minimal V4L2 MJPEG capture with mmap buffers (standard library only).

Layouts and ioctl numbers are for 64-bit Linux (x86_64 and aarch64), which share
the asm-generic ioctl encoding:

    request = dir << 30 | size << 16 | type << 8 | nr
    dir: 0 none, 1 write (user -> kernel), 2 read (kernel -> user)

The request numbers are computed with ioc() from the structure sizes, never
hard-coded. Struct sizes on 64-bit: v4l2_capability 104, v4l2_format 208 (the
union holds a pointer, so it is 8-byte aligned and the type is followed by 4
bytes of padding), v4l2_requestbuffers 20, v4l2_buffer 88 (16-byte timeval,
8-byte union m), v4l2_fmtdesc 64.
"""

import ctypes
import errno
import fcntl
import mmap
import os
import select

from .errors import DeviceBusy, StreamError

IOC_NONE, IOC_WRITE, IOC_READ = 0, 1, 2


def ioc(direction, type_, nr, size):
    """Build an ioctl request number (asm-generic layout)."""
    if isinstance(type_, str):
        type_ = ord(type_)
    return (direction << 30) | (size << 16) | (type_ << 8) | nr


def iow(type_, nr, size):
    return ioc(IOC_WRITE, type_, nr, size)


def ior(type_, nr, size):
    return ioc(IOC_READ, type_, nr, size)


def iowr(type_, nr, size):
    return ioc(IOC_READ | IOC_WRITE, type_, nr, size)


V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_MEMORY_MMAP = 1
V4L2_FIELD_ANY = 0
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000


def fourcc(text):
    a, b, c, d = text.encode("ascii")
    return a | (b << 8) | (c << 16) | (d << 24)


V4L2_PIX_FMT_MJPEG = fourcc("MJPG")


class v4l2_capability(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_uint8 * 16),
        ("card", ctypes.c_uint8 * 32),
        ("bus_info", ctypes.c_uint8 * 32),
        ("version", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("device_caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class v4l2_pix_format(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelformat", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("bytesperline", ctypes.c_uint32),
        ("sizeimage", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("priv", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("ycbcr_enc", ctypes.c_uint32),
        ("quantization", ctypes.c_uint32),
        ("xfer_func", ctypes.c_uint32),
    ]


class _fmt_union(ctypes.Union):
    # The kernel union is 200 bytes and 8-byte aligned (v4l2_window has pointers).
    _fields_ = [
        ("pix", v4l2_pix_format),
        ("raw_data", ctypes.c_uint8 * 200),
        ("_align", ctypes.c_uint64 * 25),
    ]


class v4l2_format(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("fmt", _fmt_union),
    ]


class v4l2_requestbuffers(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("flags", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 3),
    ]


class timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class v4l2_timecode(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("frames", ctypes.c_uint8),
        ("seconds", ctypes.c_uint8),
        ("minutes", ctypes.c_uint8),
        ("hours", ctypes.c_uint8),
        ("userbits", ctypes.c_uint8 * 4),
    ]


class _buffer_m(ctypes.Union):
    _fields_ = [
        ("offset", ctypes.c_uint32),
        ("userptr", ctypes.c_ulong),
        ("planes", ctypes.c_void_p),
        ("fd", ctypes.c_int32),
    ]


class v4l2_buffer(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("bytesused", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("timestamp", timeval),
        ("timecode", v4l2_timecode),
        ("sequence", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("m", _buffer_m),
        ("length", ctypes.c_uint32),
        ("reserved2", ctypes.c_uint32),
        ("request_fd", ctypes.c_int32),
    ]


class v4l2_fmtdesc(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("description", ctypes.c_uint8 * 32),
        ("pixelformat", ctypes.c_uint32),
        ("mbus_code", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


_V = ord("V")
VIDIOC_QUERYCAP = ior(_V, 0, ctypes.sizeof(v4l2_capability))
VIDIOC_ENUM_FMT = iowr(_V, 2, ctypes.sizeof(v4l2_fmtdesc))
VIDIOC_S_FMT = iowr(_V, 5, ctypes.sizeof(v4l2_format))
VIDIOC_REQBUFS = iowr(_V, 8, ctypes.sizeof(v4l2_requestbuffers))
VIDIOC_QUERYBUF = iowr(_V, 9, ctypes.sizeof(v4l2_buffer))
VIDIOC_QBUF = iowr(_V, 15, ctypes.sizeof(v4l2_buffer))
VIDIOC_DQBUF = iowr(_V, 17, ctypes.sizeof(v4l2_buffer))
VIDIOC_STREAMON = iow(_V, 18, ctypes.sizeof(ctypes.c_int))
VIDIOC_STREAMOFF = iow(_V, 19, ctypes.sizeof(ctypes.c_int))


def xioctl(fd, request, arg, ioctl=fcntl.ioctl):
    """ioctl that retries on EINTR."""
    while True:
        try:
            return ioctl(fd, request, arg)
        except InterruptedError:
            continue


def supports_mjpeg_capture(path, ioctl=fcntl.ioctl):
    """True if the node can capture video and offers MJPG (not a metadata node)."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        cap = v4l2_capability()
        xioctl(fd, VIDIOC_QUERYCAP, cap, ioctl)
        caps = cap.device_caps if cap.capabilities & V4L2_CAP_DEVICE_CAPS else cap.capabilities
        if not caps & V4L2_CAP_VIDEO_CAPTURE:
            return False
        index = 0
        while True:
            desc = v4l2_fmtdesc()
            desc.index = index
            desc.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
            try:
                xioctl(fd, VIDIOC_ENUM_FMT, desc, ioctl)
            except OSError:
                return False
            if desc.pixelformat == V4L2_PIX_FMT_MJPEG:
                return True
            index += 1
    except OSError:
        return False
    finally:
        os.close(fd)


class MjpegCapture:
    """MJPEG capture on an already open video node fd (does not own the fd)."""

    def __init__(self, fd, width=1536, height=1152, buffers=4, ioctl=fcntl.ioctl):
        self.fd = fd
        self.width = width
        self.height = height
        self.n_buffers = buffers
        self._ioctl = ioctl
        self._maps = []
        self._streaming = False

    def _call(self, request, arg):
        return xioctl(self.fd, request, arg, self._ioctl)

    def start(self):
        fmt = v4l2_format()
        fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
        fmt.fmt.pix.width = self.width
        fmt.fmt.pix.height = self.height
        fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG
        fmt.fmt.pix.field = V4L2_FIELD_ANY
        try:
            self._call(VIDIOC_S_FMT, fmt)
            pix = fmt.fmt.pix
            if (pix.width, pix.height, pix.pixelformat) != (
                self.width, self.height, V4L2_PIX_FMT_MJPEG,
            ):
                raise StreamError(
                    f"driver did not accept MJPG {self.width}x{self.height} "
                    f"(got {pix.width}x{pix.height})"
                )
            req = v4l2_requestbuffers()
            req.count = self.n_buffers
            req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
            req.memory = V4L2_MEMORY_MMAP
            self._call(VIDIOC_REQBUFS, req)
            if req.count < 2:
                raise StreamError("driver granted too few capture buffers")
            for index in range(req.count):
                buf = self._new_buffer(index)
                self._call(VIDIOC_QUERYBUF, buf)
                self._maps.append(
                    mmap.mmap(self.fd, buf.length, mmap.MAP_SHARED, mmap.PROT_READ,
                              offset=buf.m.offset)
                )
                self._call(VIDIOC_QBUF, self._new_buffer(index))
            self._call(VIDIOC_STREAMON, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE))
            self._streaming = True
        except OSError as exc:
            self._release()
            if exc.errno == errno.EBUSY:
                raise DeviceBusy() from exc
            raise
        except StreamError:
            self._release()
            raise

    @staticmethod
    def _new_buffer(index):
        buf = v4l2_buffer()
        buf.index = index
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
        buf.memory = V4L2_MEMORY_MMAP
        return buf

    def frames(self, should_stop, timeout=0.5):
        """Yield the used bytes of each dequeued buffer until should_stop() is true."""
        while not should_stop():
            ready, _, _ = select.select([self.fd], [], [], timeout)
            if not ready:
                continue
            buf = self._new_buffer(0)
            try:
                self._call(VIDIOC_DQBUF, buf)
            except BlockingIOError:
                continue
            data = self._maps[buf.index][:buf.bytesused]
            # Requeue right away; the bytes were copied out of the mapping above.
            self._call(VIDIOC_QBUF, self._new_buffer(buf.index))
            if data:
                yield data

    def _release(self):
        for m in self._maps:
            try:
                m.close()
            except (BufferError, ValueError):
                pass
        self._maps = []

    def stop(self):
        if self._streaming:
            self._streaming = False
            try:
                self._call(VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE))
            except OSError:
                pass
        self._release()
