# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""The vendor extension unit through UVCIOC_CTRL_QUERY.

The unit id is found by GUID (uvcdesc.py); XU_UNIT = 3 is the Aura Pro's id and the default.

Only the selectors and payloads documented in docs/protocol.md are ever sent;
anything else raises ValueError before it reaches the device.
"""

import ctypes
import fcntl
import struct

from .errors import SelectorNotDeclared
from .v4l2 import IOC_READ, IOC_WRITE, ioc, xioctl

XU_UNIT = 3

UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_LEN = 0x85


class uvc_xu_control_query(ctypes.Structure):
    """struct uvc_xu_control_query (16 bytes on 64-bit)."""

    _fields_ = [
        ("unit", ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("data", ctypes.c_void_p),
    ]


UVCIOC_CTRL_QUERY = ioc(IOC_READ | IOC_WRITE, ord("u"), 0x21,
                        ctypes.sizeof(uvc_xu_control_query))

# Selectors (protocol.md).
SEL_STATE = 0x0A      # SET: capture; GET (4): state
SEL_SIZES = 0x0B      # GET (8): two u32 LE, page and laser JPEG sizes
SEL_ACK = 0x0D        # SET: acknowledge the pending pair
SEL_EXPOSURE = 0x0F   # SET: exposure
SEL_PEDAL = 0x11      # GET (4): hard-capture (pedal) state, 7a 20 xx a7; read only here
SEL_READY = 0x1B      # GET (1): ready
SEL_MODEL = 0x1F      # GET (5): model string

# Payloads.
PAYLOAD_CAPTURE = bytes.fromhex("7a10a900")
PAYLOAD_ACK = bytes.fromhex("7a20a900a7")
PAYLOAD_CAPTURE_5 = bytes.fromhex("7a10a900a7")  # the 5-byte form, tried on ET26 only by `probe`
PAYLOAD_EXPOSURE_PREFIX = bytes.fromhex("7a30b9")

EXPOSURE_MIN, EXPOSURE_MAX = 0, 4000

GET_LENGTHS = {SEL_STATE: 4, SEL_SIZES: 8, SEL_PEDAL: 4, SEL_READY: 1, SEL_MODEL: 5}


def exposure_payload(value):
    """7a 30 b9 <u16 LE>, value clamped to 0..4000."""
    value = max(EXPOSURE_MIN, min(EXPOSURE_MAX, int(value)))
    return PAYLOAD_EXPOSURE_PREFIX + struct.pack("<H", value)


def _set_allowed(selector, data):
    if selector == SEL_STATE:
        return data in (PAYLOAD_CAPTURE, PAYLOAD_CAPTURE_5)
    if selector == SEL_ACK:
        return data == PAYLOAD_ACK
    if selector == SEL_EXPOSURE:
        return (len(data) == 5 and data.startswith(PAYLOAD_EXPOSURE_PREFIX)
                and struct.unpack("<H", data[3:])[0] <= EXPOSURE_MAX)
    return False


class ExtensionUnit:
    def __init__(self, fd, ioctl=fcntl.ioctl, unit=XU_UNIT, declared=None):
        self.fd = fd
        # Declared selectors (from bmControls); None = unknown, nothing is filtered.
        self.declared = None if declared is None else set(declared)
        self.unit = unit
        self._ioctl = ioctl

    def _query(self, selector, query, buf):
        q = uvc_xu_control_query()
        q.unit = self.unit
        q.selector = selector
        q.query = query
        q.size = len(buf)
        q.data = ctypes.addressof(buf)
        xioctl(self.fd, UVCIOC_CTRL_QUERY, q, self._ioctl)

    def _get_len(self, selector):
        buf = (ctypes.c_uint8 * 2)()
        self._query(selector, UVC_GET_LEN, buf)
        return struct.unpack("<H", bytes(buf))[0]

    def _check_declared(self, selector):
        if self.declared is not None and selector not in self.declared:
            raise SelectorNotDeclared(selector)

    def get(self, selector, n):
        if selector not in GET_LENGTHS:
            raise ValueError(f"selector 0x{selector:02x} must not be read")
        self._check_declared(selector)
        self._get_len(selector)  # like the vendor app; the answer is not needed
        buf = (ctypes.c_uint8 * n)()
        self._query(selector, UVC_GET_CUR, buf)
        return bytes(buf)

    def set(self, selector, data):
        data = bytes(data)
        if not _set_allowed(selector, data):
            raise ValueError(f"refusing to send {data.hex()} to selector 0x{selector:02x}")
        self._check_declared(selector)
        self._get_len(selector)
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        self._query(selector, UVC_SET_CUR, buf)

    # Named commands.

    def state(self):
        return self.get(SEL_STATE, 4)[0]

    def sizes(self):
        return parse_sizes(self.get(SEL_SIZES, 8))

    def capture(self):
        self.set(SEL_STATE, PAYLOAD_CAPTURE)

    def ack(self):
        self.set(SEL_ACK, PAYLOAD_ACK)

    def set_exposure(self, value):
        self.set(SEL_EXPOSURE, exposure_payload(value))

    def ready(self):
        return self.get(SEL_READY, 1)[0] == 1

    def model(self):
        return self.get(SEL_MODEL, 5).split(b"\0")[0].decode("ascii", "replace")


def parse_sizes(reply):
    """Parse the 8-byte reply of selector 0x0b into (page, laser)."""
    if len(reply) != 8:
        raise ValueError("sizes reply must be 8 bytes")
    return struct.unpack("<II", reply)
