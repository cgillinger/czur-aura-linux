# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Userspace driver for the CZUR Aura Pro book scanner (standard library only)."""

from .device import AuraPro, Scan, find_device
from .errors import CzurError, DeviceBusy, DeviceNotFound, ScanIncomplete, StreamError

__version__ = "0.1.0"

__all__ = [
    "AuraPro",
    "Scan",
    "find_device",
    "CzurError",
    "DeviceBusy",
    "DeviceNotFound",
    "ScanIncomplete",
    "StreamError",
    "__version__",
]
