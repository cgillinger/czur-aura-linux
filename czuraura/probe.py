# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""`czuraura probe`: a test kit that shows whether a scanner works, and logs what happened.

Read-only towards the device apart from the one documented capture (and its acknowledgement)
when --capture is given. It never writes calibration, firmware or anything persistent. Serial
numbers are never printed or logged; a serial found in sysfs is only used to scrub the output.
"""

import json
import os
import sys
import time

from . import __version__
from .device import AuraPro, list_devices
from .errors import CzurError
from .models import USB_VENDOR, model_for, still_size
from .stills import find_still
from .uvcdesc import inspect_node, resolve_unit
from .xu import ExtensionUnit

REDACTED = "<redacted>"


class Redactor:
    def __init__(self, secrets=()):
        self.secrets = [s for s in secrets if s]

    def __call__(self, text):
        for s in self.secrets:
            text = text.replace(s, REDACTED)
        return text


class StepLog:
    """Ordered events with seconds since the start; written as JSON with secrets scrubbed."""

    def __init__(self, redact=None, clock=time.monotonic):
        self._clock = clock
        self._t0 = clock()
        self.redact = redact or Redactor()
        self.events = []

    def add(self, step, **data):
        self.events.append({"t": round(self._clock() - self._t0, 4), "step": step, **data})

    def dumps(self):
        doc = {"tool": "czuraura probe", "version": __version__, "events": self.events}
        return self.redact(json.dumps(doc, indent=1, ensure_ascii=False, default=str))


class LoggingXU(ExtensionUnit):
    """ExtensionUnit that logs every register access with its timing and raw bytes."""

    def __init__(self, fd, ioctl=None, unit=None, log=None, clock=time.monotonic):
        kwargs = {} if ioctl is None else {"ioctl": ioctl}
        if unit is not None:
            kwargs["unit"] = unit
        super().__init__(fd, **kwargs)
        self.log = log
        self._clock = clock

    def get(self, selector, n):
        t = self._clock()
        try:
            data = super().get(selector, n)
        except BaseException as exc:
            self.log.add("xu_get", selector=f"0x{selector:02x}", error=str(exc),
                         ms=round((self._clock() - t) * 1000, 1))
            raise
        self.log.add("xu_get", selector=f"0x{selector:02x}", raw=data.hex(),
                     ms=round((self._clock() - t) * 1000, 1))
        return data

    def set(self, selector, data):
        t = self._clock()
        try:
            super().set(selector, data)
        except BaseException as exc:
            self.log.add("xu_set", selector=f"0x{selector:02x}", raw=bytes(data).hex(),
                         error=str(exc), ms=round((self._clock() - t) * 1000, 1))
            raise
        self.log.add("xu_set", selector=f"0x{selector:02x}", raw=bytes(data).hex(),
                     ms=round((self._clock() - t) * 1000, 1))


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


def _wh(size):
    return f"{size[0]}x{size[1]}" if size else "okänd"


def format_report(info):
    """Plain-Swedish report from a dict (see run_probe). Pure: no I/O."""
    lines = []
    model = info.get("model")
    if model is None:
        lines.append("Modell:           ingen känd skanner hittad")
        others = info.get("other_usb") or []
        if others:
            lines.append("Andra 04fc-enheter på USB: " + ", ".join(others))
        lines.append("Tips: sätt skannern i skannerläge (håll in vredet över 1 s, tryck sedan kort).")
        return "\n".join(lines)
    lines.append(f"Modell:           {model.label} [USB {USB_VENDOR}:{model.product_id}]")
    if not model.verified:
        lines.append("                  OBS: experimentell, otestad på riktig hårdvara.")
    lines.append(f"Videonod:         {info.get('node') or 'okänd'}")
    unit = info.get("unit")
    src = {"guid": "hittad via GUID", "fallback": "reservvärde, GUID hittades inte"}.get(
        info.get("unit_source"), "okänd källa")
    lines.append(f"Extension unit:   {unit if unit is not None else 'ej funnen'} ({src})")
    if info.get("state") is not None:
        lines.append(f"Tillståndsregister: 0x{info['state']:02x}"
                     f" ({'vilar' if info['state'] == 0 else 'skanning väntar'})")
        lines.append(f"Redo-flagga:      {'ja' if info.get('ready') else 'nej'}")
        lines.append(f"Skanningsstorlekar (byte): {info['sizes'][0]} / {info['sizes'][1]}")
        lines.append(f"Modellsträng:     {info.get('model_string') or 'okänd'}")
    else:
        lines.append("Tillståndsregister: kunde inte läsas"
                     + (f" ({info['error']})" if info.get("error") else ""))
    frames = info.get("frames") or []
    lines.append("MJPEG-bildstorlekar: " + (", ".join(_wh(f) for f in frames) if frames else "okända"))
    lines.append(f"Stillbild (förväntad): {_wh(info.get('still'))}")
    cap = info.get("capture")
    if cap is not None:
        if cap.get("ok"):
            lines.append(f"Fotografering:    lyckades på {cap['seconds']:.1f} s")
            for f in cap["files"]:
                lines.append(f"  sparad: {f['name']} ({f['bytes']} byte, {_wh(f.get('pixels'))})")
        else:
            lines.append(f"Fotografering:    MISSLYCKADES: {cap.get('error')}")
    if info.get("log_path"):
        lines.append(f"Logg:             {info['log_path']}")
    return "\n".join(lines)


def _other_usb(sysbus="/sys/bus/usb/devices"):
    out = []
    try:
        names = sorted(os.listdir(sysbus))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(sysbus, n, "idVendor")) as f:
                v = f.read().strip().lower()
            with open(os.path.join(sysbus, n, "idProduct")) as f:
                p = f.read().strip().lower()
        except OSError:
            continue
        if v == USB_VENDOR:
            out.append(f"{v}:{p}")
    return out


def _serial_of(info):
    if not info.usb_dir:
        return None
    try:
        with open(os.path.join(info.usb_dir, "serial")) as f:
            return f.read().strip() or None
    except OSError:
        return None


def capture_one(dev, log, out_dir, timeout=20.0, clock=time.monotonic, sleep=time.sleep,
                extra_wait=3.0):
    """One capture + acknowledge. Saves before acknowledging. Returns a result dict."""
    xu, t0 = dev.xu, clock()
    result = {"ok": False, "files": [], "seconds": 0.0}
    try:
        log.add("state_before", state=xu.state())
        xu.capture()
        sizes, first = (0, 0), None
        last = None
        while clock() - t0 < timeout:
            sizes = xu.sizes()
            if sizes != last:
                log.add("sizes_changed", sizes=list(sizes), since_capture_s=round(clock() - t0, 3))
                last = sizes
            if any(sizes):
                first = first or clock()
                if all(sizes) or clock() - first >= extra_wait:
                    break
            sleep(0.05)
        wanted = [s for s in sizes if s]
        if not wanted:
            raise CzurError("the scanner reported no scan sizes")
        found = {}
        while True:
            buffers = dev.ring.snapshot()
            for s in wanted:
                if s not in found:
                    still = find_still(buffers, s)
                    if still is not None:
                        found[s] = still
                        log.add("still_found", bytes=s, since_capture_s=round(clock() - t0, 3))
            if len(found) == len(set(wanted)):
                break
            dev._check_stream()
            if clock() - t0 >= timeout:
                raise CzurError("still(s) of size %s not found in the stream"
                                % [s for s in wanted if s not in found])
            sleep(0.05)
        os.makedirs(out_dir, exist_ok=True)
        names = ("probe_page.jpg", "probe_laser.jpg")
        for name, size in zip(names, sizes):
            if size in found:
                path = os.path.join(out_dir, name)
                with open(path, "wb") as f:
                    f.write(found[size])
                    f.flush()
                    os.fsync(f.fileno())
                px = jpeg_size(found[size])
                result["files"].append({"name": name, "bytes": size, "pixels": px})
                log.add("saved", file=name, bytes=size, pixels=px)
        xu.ack()  # only after everything was saved
        dev.ring.clear()
        log.add("state_after", state=xu.state(), sizes=list(xu.sizes()))
        result["ok"] = True
    except (CzurError, OSError, ValueError) as exc:
        log.add("capture_failed", error=str(exc))
        result["error"] = str(exc)
    result["seconds"] = clock() - t0
    return result


def run_probe(out, out_dir=None, log_dir=None, *, lister=list_devices, sysfs="/sys/class/video4linux",
              opener=None, clock=time.monotonic):
    """Run the probe. Returns the exit code (0 = everything asked for worked).

    `opener(path, stream, xu_class)` returns a context manager like AuraPro (tests inject it).
    """
    opener = opener or (lambda path, stream, xu_class: AuraPro(path, stream=stream,
                                                               xu_class=xu_class, sysfs=sysfs))
    base = {"model": None}
    devices = lister()
    if not devices:
        base["other_usb"] = _other_usb()
        print(format_report(base), file=out)
        return 1
    entry = devices[0]
    nodeinfo = inspect_node(entry.path, sysfs)
    model = model_for(entry.product_id)
    log = StepLog(Redactor([_serial_of(nodeinfo)]), clock=clock)
    log.add("start", platform=sys.platform, python=sys.version.split()[0],
            nodes=[d.path for d in devices], usb_ids=f"{entry.vendor_id}:{entry.product_id}")
    info = {"model": model, "node": entry.path}
    frames = nodeinfo.descriptors.mjpeg_frames if nodeinfo.descriptors else ()
    info["frames"] = list(frames)
    info["still"] = still_size(model, frames) if model else None
    log.add("descriptors", readable=nodeinfo.descriptors is not None, interface=nodeinfo.interface,
            units=[{"interface": u.interface, "unit": u.unit_id, "guid": str(u.guid)}
                   for u in (nodeinfo.descriptors.units if nodeinfo.descriptors else ())],
            mjpeg_frames=[list(f) for f in frames])
    code = 0
    try:
        stream = out_dir is not None
        with opener(entry.path, stream, lambda fd, unit=None: LoggingXU(fd, unit=unit, log=log)) as dev:
            info["unit"], info["unit_source"] = dev.unit, dev.unit_source
            log.add("unit", unit=dev.unit, source=dev.unit_source)
            st = dev.status()
            info.update(state=st["state"], ready=st["ready"], sizes=st["sizes"],
                        model_string=st["model"])
            if out_dir is not None:
                info["capture"] = capture_one(dev, log, out_dir, clock=clock)
                code = 0 if info["capture"]["ok"] else 1
    except (CzurError, OSError) as exc:
        log.add("error", error=str(exc))
        info["error"] = str(exc)
        if "unit" not in info:
            try:
                info["unit"], info["unit_source"] = resolve_unit(nodeinfo, model)
            except CzurError:
                info["unit"], info["unit_source"] = None, None
        code = 1
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        name = time.strftime("czuraura-probe-%Y%m%d-%H%M%S.json")
        path = os.path.join(log_dir, name)
        with open(path, "w") as f:
            f.write(log.dumps())
        info["log_path"] = path
    print(log.redact(format_report(info)), file=out)
    return code
