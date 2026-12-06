# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Raw USB descriptors from sysfs: where is the vendor extension unit, which frame sizes exist.

/sys/bus/usb/devices/<dev>/descriptors is readable without root. The extension unit id differs
between models (3 on the Aura Pro, 1 on the ET26 Pro) but its GUID is the same, so the GUID is
what is searched for.
"""

import dataclasses
import os
import uuid

from .errors import CzurError

# {63610682-5070-49ab-b8cc-b3855e8d221d}, as lsusb prints it. In the descriptor the first three
# fields are little endian, hence bytes_le.
XU_GUID = uuid.UUID("63610682-5070-49ab-b8cc-b3855e8d221d")

_CLASS_VIDEO = 14
_SUB_CONTROL, _SUB_STREAMING = 1, 2
_CS_INTERFACE = 0x24
_VC_EXTENSION_UNIT = 0x06
_VS_FORMAT_MJPEG = 0x06
_VS_FRAME_MJPEG = 0x07
# Other VS format descriptors: after one of these, frames no longer belong to MJPEG.
_VS_OTHER_FORMATS = {0x04, 0x0A, 0x0C, 0x10, 0x12, 0x13, 0x16, 0x1A}


class ExtensionUnitNotFound(CzurError):
    """The vendor extension unit could not be located."""


@dataclasses.dataclass(frozen=True)
class XUnit:
    interface: int
    unit_id: int
    guid: uuid.UUID


@dataclasses.dataclass(frozen=True)
class Descriptors:
    units: tuple          # of XUnit, in VideoControl interfaces only
    mjpeg_frames: tuple   # of (width, height), unique, in the order listed


def parse_descriptors(blob):
    """Parse a sysfs `descriptors` blob. Never raises on truncated or odd data."""
    units, frames = [], []
    iface = klass = sub = None
    in_mjpeg = False
    i = 0
    while i + 2 <= len(blob):
        length, dtype = blob[i], blob[i + 1]
        if length < 2 or i + length > len(blob):
            break
        d = blob[i:i + length]
        if dtype == 4 and length >= 9:                       # interface descriptor
            iface, klass, sub = d[2], d[5], d[6]
            in_mjpeg = False
        elif dtype == _CS_INTERFACE and klass == _CLASS_VIDEO and length >= 3:
            subtype = d[2]
            if sub == _SUB_CONTROL and subtype == _VC_EXTENSION_UNIT and length >= 20:
                units.append(XUnit(iface, d[3], uuid.UUID(bytes_le=bytes(d[4:20]))))
            elif sub == _SUB_STREAMING:
                if subtype == _VS_FORMAT_MJPEG:
                    in_mjpeg = True
                elif subtype in _VS_OTHER_FORMATS:
                    in_mjpeg = False
                elif subtype == _VS_FRAME_MJPEG and in_mjpeg and length >= 9:
                    wh = (int.from_bytes(d[5:7], "little"), int.from_bytes(d[7:9], "little"))
                    if wh not in frames:
                        frames.append(wh)
        i += length
    return Descriptors(tuple(units), tuple(frames))


def find_unit(parsed, guid=XU_GUID, interface=None):
    """The unit id of the extension unit with `guid`, preferring `interface`; None if absent."""
    found = [u for u in parsed.units if u.guid == guid]
    if interface is not None and any(u.interface == interface for u in found):
        found = [u for u in found if u.interface == interface]
    return found[0].unit_id if found else None


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


@dataclasses.dataclass(frozen=True)
class NodeInfo:
    usb_dir: str | None
    vendor: str | None
    product: str | None
    interface: int | None
    descriptors: Descriptors | None   # None = could not be read
    usb_path: str | None


def inspect_node(path, sysfs="/sys/class/video4linux"):
    """Map /dev/videoN to its USB device through sysfs and read what is known about it."""
    name = os.path.basename(path)
    try:
        iface_dir = os.path.realpath(os.path.join(sysfs, name, "device"))
        usb_dir = os.path.dirname(iface_dir)
    except OSError:
        return NodeInfo(None, None, None, None, None, None)
    if not os.path.isdir(os.path.join(sysfs, name)):
        return NodeInfo(None, None, None, None, None, None)
    vendor = (_read(os.path.join(usb_dir, "idVendor")) or "").lower() or None
    product = (_read(os.path.join(usb_dir, "idProduct")) or "").lower() or None
    num = _read(os.path.join(iface_dir, "bInterfaceNumber"))
    try:
        interface = int(num, 16) if num else None
    except ValueError:
        interface = None
    desc = None
    try:
        with open(os.path.join(usb_dir, "descriptors"), "rb") as f:
            desc = parse_descriptors(f.read())
    except OSError:
        pass
    return NodeInfo(usb_dir, vendor, product, interface, desc, os.path.basename(usb_dir))


def resolve_unit(info, model):
    """(unit id, source) where source is "guid" or "fallback"; raises ExtensionUnitNotFound."""
    if info.descriptors is not None:
        unit = find_unit(info.descriptors, XU_GUID, info.interface)
        if unit is not None:
            return unit, "guid"
    if model is not None and model.fallback_unit is not None:
        return model.fallback_unit, "fallback"
    raise ExtensionUnitNotFound(
        "could not find the vendor extension unit in the USB descriptors "
        "(and there is no safe default for this model)")
