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
from .errors import CzurError, SelectorNotDeclared
from .models import USB_VENDOR, model_for, still_size
from .stills import find_still, iter_jpegs
from .uvcdesc import declared_selectors, inspect_node, resolve_unit, resolve_unit_full
from .v4l2 import MjpegCapture
from .xu import (ExtensionUnit, PAYLOAD_CAPTURE, PAYLOAD_CAPTURE_5, SEL_MODEL, SEL_PEDAL, SEL_READY,
                 SEL_SIZES, SEL_STATE)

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

    def __init__(self, fd, ioctl=None, unit=None, declared=None, log=None, clock=time.monotonic):
        kwargs = {} if ioctl is None else {"ioctl": ioctl}
        if unit is not None:
            kwargs["unit"] = unit
        super().__init__(fd, declared=declared, **kwargs)
        self.log = log
        self._clock = clock

    def get(self, selector, n):
        t = self._clock()
        try:
            data = super().get(selector, n)
        except SelectorNotDeclared as exc:
            self.log.add("xu_get", selector=f"0x{selector:02x}", skipped=str(exc))
            raise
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
        except SelectorNotDeclared as exc:
            self.log.add("xu_set", selector=f"0x{selector:02x}", raw=bytes(data).hex(), skipped=str(exc))
            raise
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
    decl = info.get("declared")
    if decl is not None:
        lines.append("Deklarerade selektorer: " + (", ".join(f"0x{x:02x}" for x in sorted(decl)) or "inga"))
    na = "ej läsbar"
    if info.get("state") is not None:
        lines.append(f"Tillståndsregister: 0x{info['state']:02x}"
                     f" ({'vilar' if info['state'] == 0 else 'skanning väntar'})")
    else:
        lines.append(f"Tillståndsregister: {na}")
    ready = info.get("ready")
    lines.append(f"Redo-flagga:      {na if ready is None else ('ja' if ready else 'nej')}")
    sizes = info.get("sizes")
    lines.append("Skanningsstorlekar (byte): " + (f"{sizes[0]} / {sizes[1]}" if sizes else na))
    lines.append(f"Modellsträng:     {info.get('model_string') or na}")
    if info.get("error"):
        lines.append(f"Fel:              {info['error']}")
    frames = info.get("frames") or []
    lines.append("MJPEG-bildstorlekar: " + (", ".join(_wh(f) for f in frames) if frames else "okända"))
    lines.append(f"Stillbild (förväntad): {_wh(info.get('still'))}")
    exps = info.get("experiments")
    if exps is not None:
        lines.append("Sammanfattning:   " + summarize_experiments(exps))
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


def _hex4(raw):
    if not raw:
        return "ej läsbar"
    return " ".join([raw[:2].hex()] + [f"{b:02x}" for b in raw[2:]])


def summarize_experiments(exps):
    """One Swedish line: "A: ... / B: ... / C: ..." from the experiment results. Pure."""
    parts = []
    a = exps.get("A")
    if a is None or a.get("skipped"):
        parts.append("A: hoppad över")
    elif a.get("ok"):
        parts.append(f"A: bild {_wh(a.get('pixels'))} sparad")
    else:
        parts.append(f"A: misslyckades ({a.get('error', 'ingen bild')})")
    b = exps.get("B")
    if b is None or b.get("skipped"):
        parts.append("B: hoppad över")
    elif b.get("error") and not b.get("saved"):
        parts.append(f"B: misslyckades ({b['error']})")
    elif b.get("saved"):
        parts.append("B: stillbild kom " + ", ".join(_wh(x) for x in b["saved"]))
    else:
        parts.append("B: ingen stillbild kom")
    c = exps.get("C") or {}
    if c.get("skipped") or (c.get("before") is None and c.get("after") is None):
        parts.append("C: " + (c.get("skipped") or "ej läsbar"))
    else:
        parts.append(f"C: före {_hex4(c.get('before'))}, efter {_hex4(c.get('after'))}")
    return " / ".join(parts)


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


class Session:
    """The video node opened for one experiment: xu + (optionally) a running MJPEG stream.

    Each experiment opens its own session so one failure cannot affect the next."""

    def __init__(self, path, size, log, sysfs, stream=True):
        self.path, self.size, self.log, self.sysfs, self.stream = path, size, log, sysfs, stream
        self.fd = self.source = self.xu = None

    def __enter__(self):
        info = inspect_node(self.path, self.sysfs)
        model = model_for(info.product) if info.vendor == USB_VENDOR else None
        unit, _, declared = resolve_unit_full(info, model)
        self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        try:
            self.xu = LoggingXU(self.fd, unit=unit, declared=declared, log=self.log)
            if self.stream:
                self.source = MjpegCapture(self.fd, *self.size)
                self.source.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        if self.source is not None:
            self.source.stop()
            self.source = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def frames(self, seconds, stop_when=None, clock=time.monotonic):
        """Yield (t, bytes, (w, h) or None, complete) for every JPEG for `seconds`."""
        t0 = clock()
        done = lambda: clock() - t0 >= seconds or (stop_when is not None and stop_when())
        for buf in self.source.frames(done):
            t = clock() - t0
            spans = list(iter_jpegs(buf))
            if spans:
                for start, end, _ in spans:
                    chunk = buf[start:end]
                    yield t, bytes(chunk), jpeg_size(chunk), True
            else:
                yield t, bytes(buf), jpeg_size(buf), False


def run_experiment(name, fn, log, clock=time.monotonic):
    """Run one experiment; whatever it raises is logged and returned as a failure."""
    t0 = clock()
    log.add("experiment_start", name=name)
    try:
        result = fn()
    except SelectorNotDeclared as exc:
        result = {"ok": False, "skipped": str(exc)}
    except Exception as exc:  # noqa: BLE001 - one experiment must never stop the next
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    log.add("experiment_end", name=name, seconds=round(clock() - t0, 3),
            result={k: v for k, v in result.items() if k != "raw"})
    return result


def _read_pedal(path, log, sysfs):
    """Selector 0x11, GET only. Returns the raw bytes, or None."""
    try:
        with Session(path, None, log, sysfs, stream=False) as s:
            return s.xu.get(SEL_PEDAL, 4)
    except (CzurError, OSError):
        return None


def experiment_a(path, size, out_dir, log, sysfs, seconds=20.0):
    """Plain UVC still: biggest MJPEG size, drop 2 frames, save the 3rd. No vendor commands."""
    with Session(path, size, log, sysfs) as s:
        n = 0
        for t, data, wh, complete in s.frames(seconds, stop_when=lambda: n >= 3):
            n += 1
            log.add("a_frame", n=n, t=round(t, 3), bytes=len(data), pixels=wh, complete=complete)
            if n == 3:
                os.makedirs(out_dir, exist_ok=True)
                with open(os.path.join(out_dir, "probe_full.jpg"), "wb") as f:
                    f.write(data)
                return {"ok": True, "pixels": wh, "bytes": len(data), "file": "probe_full.jpg"}
    return {"ok": False, "error": f"only {n} frame(s) arrived", "frames": n}


def experiment_b(path, preview, out_dir, log, sysfs, seconds=12.0, max_saved=3):
    """Vendor capture on the preview stream; save frames whose size differs from the preview."""
    with Session(path, preview, log, sysfs) as s:
        for payload in (PAYLOAD_CAPTURE_5, PAYLOAD_CAPTURE):
            try:
                s.xu.set(SEL_STATE, payload)
                break
            except SelectorNotDeclared:
                raise
            except (OSError, CzurError) as exc:
                log.add("b_capture_payload_failed", raw=payload.hex(), error=str(exc))
        else:
            return {"ok": False, "error": "the capture command was refused"}
        seen, saved, other = 0, [], []
        for t, data, wh, complete in s.frames(seconds):
            seen += 1
            if wh != tuple(preview):
                other.append([round(t, 3), len(data), wh, complete])
                if len(saved) < max_saved:
                    name = f"probe_still_{len(saved) + 1}.jpg"
                    os.makedirs(out_dir, exist_ok=True)
                    with open(os.path.join(out_dir, name), "wb") as f:
                        f.write(data)
                    saved.append(wh)
        log.add("b_frames", total=seen, differing=other)
        for sel, n in ((SEL_STATE, 4), (SEL_SIZES, 8)):
            try:
                s.xu.get(sel, n)
            except (CzurError, OSError):
                pass
        return {"ok": bool(saved), "frames": seen, "saved": saved}


def run_experiments(path, frames, still, out_dir, log, sysfs, declared):
    preview = (1536, 1152)
    res = {}
    c_before = _read_pedal(path, log, sysfs)
    biggest = max(frames, key=lambda wh: wh[0] * wh[1]) if frames else None
    if biggest is None:
        res["A"] = {"ok": False, "error": "no MJPEG frame size listed"}
    else:
        res["A"] = run_experiment("A", lambda: experiment_a(path, biggest, out_dir, log, sysfs), log)
    if declared is not None and SEL_STATE not in declared:
        res["B"] = {"ok": False, "skipped": "skipped: selector not declared"}
    else:
        res["B"] = run_experiment("B", lambda: experiment_b(path, preview, out_dir, log, sysfs), log)
    c_after = _read_pedal(path, log, sysfs)
    res["C"] = {"before": c_before, "after": c_after}
    if c_before is None and c_after is None and declared is not None and SEL_PEDAL not in declared:
        res["C"]["skipped"] = "skipped: selector not declared"
    log.add("pedal_state", before=c_before.hex() if c_before else None,
            after=c_after.hex() if c_after else None)
    return res


def _read_optional(log, name, fn):
    """Optional read: any failure is logged and gives None, never aborts the probe."""
    try:
        return fn()
    except SelectorNotDeclared:
        return None
    except (CzurError, OSError, ValueError) as exc:
        log.add("optional_read_failed", what=name, error=str(exc))
        return None


def run_probe(out, out_dir=None, log_dir=None, *, lister=list_devices, sysfs="/sys/class/video4linux",
              opener=None, clock=time.monotonic, experiments=None):
    """Run the probe. Returns the exit code (0 = everything asked for worked).

    `opener(path, stream, xu_class)` returns a context manager like AuraPro (tests inject it).
    With out_dir, a model whose unit lacks selector 0x0b or 0x0d (the ET26 Pro) runs the
    experiments A/B/C; `experiments=True` forces them on any model, False forces the old
    capture/ack sequence.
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
            units=[{"interface": u.interface, "unit": u.unit_id, "guid": str(u.guid),
                    "bmControls": u.controls.hex(),
                    "declared": declared_selectors(u.controls)}
                   for u in (nodeinfo.descriptors.units if nodeinfo.descriptors else ())],
            mjpeg_frames=[list(f) for f in frames])
    code = 0
    declared = None
    try:
        _, _, declared = resolve_unit_full(nodeinfo, model)
    except CzurError:
        pass
    info["declared"] = declared
    try:
        with opener(entry.path, False, lambda fd, unit=None, declared=None: LoggingXU(
                fd, unit=unit, declared=declared, log=log)) as dev:
            info["unit"], info["unit_source"] = dev.unit, dev.unit_source
            log.add("unit", unit=dev.unit, source=dev.unit_source)
            xu = dev.xu
            info["ready"] = _read_optional(log, "ready", xu.ready)
            info["state"] = _read_optional(log, "state", xu.state)
            info["sizes"] = _read_optional(log, "sizes", xu.sizes)
            info["model_string"] = _read_optional(log, "model_string", xu.model)
    except (CzurError, OSError) as exc:
        log.add("error", error=str(exc))
        info["error"] = str(exc)
        if "unit" not in info:
            try:
                info["unit"], info["unit_source"] = resolve_unit(nodeinfo, model)
            except CzurError:
                info["unit"], info["unit_source"] = None, None
        code = 1
    if out_dir is not None and "unit" in info and info["unit"] is not None:
        use_exp = experiments
        if use_exp is None:
            use_exp = declared is not None and not {SEL_SIZES, 0x0D} <= declared
        if use_exp:
            info["experiments"] = run_experiments(entry.path, frames, info["still"], out_dir,
                                                  log, sysfs, declared)
            exps = info["experiments"]
            code = 0 if (exps["A"].get("ok") or exps["B"].get("ok")) else 1
        else:
            try:
                with opener(entry.path, True, lambda fd, unit=None, declared=None: LoggingXU(
                        fd, unit=unit, declared=declared, log=log)) as dev:
                    info["capture"] = capture_one(dev, log, out_dir, clock=clock)
                    code = 0 if info["capture"]["ok"] else 1
            except (CzurError, OSError) as exc:
                log.add("error", error=str(exc))
                info["capture"] = {"ok": False, "error": str(exc), "files": []}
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
