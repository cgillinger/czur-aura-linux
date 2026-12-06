# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Userspace driver for the CZUR Aura Pro book scanner (standard library only)."""

from .device import AuraPro, DeviceEntry, Preview, Scan, StreamHealth, find_device, list_devices
from .streamstill import StreamEvent, StreamStillScanner, list_stream_scanners
from .errors import (CzurError, DeviceBusy, DeviceGone, DeviceNotFound, ScanIncomplete,
                     StreamError, StreamLost)

__version__ = "0.2.0"

__all__ = [
    "AuraPro",
    "DeviceEntry",
    "Preview",
    "Scan",
    "StreamHealth",
    "StreamEvent",
    "StreamStillScanner",
    "list_stream_scanners",
    "find_device",
    "list_devices",
    "CzurError",
    "DeviceBusy",
    "DeviceGone",
    "DeviceNotFound",
    "ScanIncomplete",
    "StreamError",
    "StreamLost",
    "__version__",
]
