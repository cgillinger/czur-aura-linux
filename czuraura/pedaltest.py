# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""`czuraura pedal-test`: does the scanner's pedal/button produce a signal? One command, no files.

The pedal of the ET26 Pro arrives as a Linux input device (uvcvideo's "button" device, usually
KEY_CAMERA) that only reports while the camera streams. This finds the video node and the input
device of the same USB device through sysfs, streams the preview, and records every input event.
No vendor (XU) command is sent and nothing is written to disk.
"""

import os
import select
import struct
import threading
import time

from .device import list_devices
from .models import model_for
from .stills import iter_jpegs
from .probe import jpeg_size
from .uvcdesc import inspect_node
from .v4l2 import MjpegCapture

EV_SYN, EV_KEY, EV_MSC = 0, 1, 4
EVENT_FORMAT = "llHHi"           # struct input_event on 64-bit Linux: 24 bytes
EVENT_SIZE = struct.calcsize(EVENT_FORMAT)
KEY_NAMES = {212: "KEY_CAMERA", 28: "KEY_ENTER", 57: "KEY_SPACE", 87: "KEY_F11", 88: "KEY_F12",
             113: "KEY_MUTE", 115: "KEY_VOLUMEUP", 114: "KEY_VOLUMEDOWN", 528: "KEY_FOCUS",
             0x110: "BTN_LEFT", 0x100: "BTN_0", 0x101: "BTN_1", 0x130: "BTN_SOUTH"}
TYPE_NAMES = {EV_SYN: "EV_SYN", EV_KEY: "EV_KEY", EV_MSC: "EV_MSC", 2: "EV_REL", 3: "EV_ABS"}


def parse_events(data):
    """Whole input_event records in `data` -> list of (type, code, value)."""
    out = []
    for i in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
        _, _, etype, code, value = struct.unpack_from(EVENT_FORMAT, data, i)
        out.append((etype, code, value))
    return out


def event_label(etype, code):
    if etype == EV_KEY:
        return KEY_NAMES.get(code, f"KEY_{code}")
    return TYPE_NAMES.get(etype, f"type{etype}") + f"/{code}"


def find_input_devices(usb_dir, dev="/dev/input"):
    """[(event path, input name)] for every input device under the USB device's interfaces."""
    found = []
    if not usb_dir:
        return found
    try:
        interfaces = sorted(os.listdir(usb_dir))
    except OSError:
        return found
    for iface in interfaces:
        base = os.path.join(usb_dir, iface, "input")
        if ":" not in iface or not os.path.isdir(base):
            continue
        for inp in sorted(os.listdir(base)):
            idir = os.path.join(base, inp)
            if not inp.startswith("input") or not os.path.isdir(idir):
                continue
            name = ""
            try:
                with open(os.path.join(idir, "name")) as f:
                    name = f.read().strip()
            except OSError:
                pass
            for ev in sorted(os.listdir(idir)):
                if ev.startswith("event") and ev[5:].isdigit():
                    found.append((os.path.join(dev, ev), name))
    return found


def verdict(events, frames, other_frames, seconds, input_found=True, stream_ok=True):
    """The one-line Swedish verdict. `events` = list of (t, type, code, value)."""
    presses = [e for e in events if e[1] == EV_KEY and e[3] == 1]
    if presses:
        names = sorted({event_label(EV_KEY, e[2]) for e in presses})
        return f"PEDALEN FUNGERAR: {len(presses)} tryck uppfattades ({', '.join(names)})"
    if not input_found:
        return ("INGEN PEDALSIGNAL: hittade ingen knappenhet (input) för skannern "
                f"(bilder i strömmen: {frames})")
    other = [e for e in events if e[1] != EV_SYN]
    if other:
        return (f"OKLAR PEDALSIGNAL: {len(other)} händelse(r) kom men inget tryck (värde 1) "
                f"(bilder i strömmen: {frames})")
    note = "" if stream_ok else ", OBS: strömmen startade inte"
    note += f", bilder med annan storlek: {other_frames}" if other_frames else ""
    return f"INGEN PEDALSIGNAL: inget kom från skannerns knapp på {seconds} s (bilder i strömmen: {frames}{note})"


class EventReader:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)   # may raise PermissionError

    def read(self, timeout):
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return []
        try:
            return parse_events(os.read(self.fd, EVENT_SIZE * 64))
        except BlockingIOError:
            return []

    def close(self):
        os.close(self.fd)


class FrameCounter:
    """Streams the preview in a thread and counts frames; notes frames of another size."""

    def __init__(self, path, size):
        self.path, self.size = path, tuple(size)
        self.frames = 0
        self.other = []          # (seconds, bytes, (w, h))
        self.error = None
        self._stop = threading.Event()
        self._thread = None
        self._fd = self._cap = None

    def start(self, clock=time.monotonic):
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        try:
            self._cap = MjpegCapture(self._fd, *self.size)
            self._cap.start()
        except BaseException:
            self.stop()
            raise
        self._t0 = clock()
        self._thread = threading.Thread(target=self._run, args=(clock,), daemon=True)
        self._thread.start()

    def _run(self, clock):
        try:
            for buf in self._cap.frames(self._stop.is_set):
                for start, end, _ in iter_jpegs(buf) or ():
                    self.frames += 1
                    wh = jpeg_size(buf[start:end])
                    if wh != self.size:
                        self.other.append((round(clock() - self._t0, 1), end - start, wh))
        except BaseException as exc:  # reported in the summary
            self.error = exc

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if self._cap is not None:
            self._cap.stop()
            self._cap = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def run_pedal_test(out, seconds=30, *, lister=list_devices, sysfs="/sys/class/video4linux",
                   reader_factory=EventReader, counter_factory=FrameCounter,
                   clock=time.monotonic):
    """Returns 0 if a press was seen, 1 if not, 2 if the input device may not be opened."""
    devices = lister()
    if not devices:
        print("Hittar ingen skanner. Sätt den i skannerläge och kontrollera USB-kabeln.", file=out)
        return 1
    entry = devices[0]
    model = model_for(entry.product_id)
    preview = model.preview if model else (1536, 1152)
    info = inspect_node(entry.path, sysfs)
    inputs = find_input_devices(info.usb_dir)
    print(f"Skanner: {model.label if model else entry.product_id} [USB {entry.vendor_id}:{entry.product_id}]",
          file=out)
    print(f"Videonod: {entry.path}", file=out)
    print("Knappenhet: " + (", ".join(f"{p} ({n})" for p, n in inputs) or "hittades inte"), file=out)
    readers = []
    try:
        for path, _ in inputs:
            readers.append((path, reader_factory(path)))
    except PermissionError:
        for _, r in readers:
            r.close()
        print("Ingen behörighet att läsa knappenheten. Kör samma kommando med sudo framför.", file=out)
        return 2
    except OSError as exc:
        print(f"Kunde inte öppna knappenheten: {exc}", file=out)
    counter = counter_factory(entry.path, preview)
    stream_ok = True
    try:
        counter.start()
    except Exception as exc:  # noqa: BLE001 - the listening is still worth doing
        stream_ok = False
        print(f"Strömmen kunde inte startas ({exc}); lyssnar på knappen ändå.", file=out)
    events = []
    try:
        print(f"Trampa på pedalen 2–3 gånger nu ({seconds} sekunder)…", file=out)
        t0 = clock()
        next_mark = seconds - 5
        while clock() - t0 < seconds:
            left = seconds - (clock() - t0)
            if left <= next_mark:
                print(f"  {int(left + 0.5)} s kvar …", file=out)
                next_mark -= 5
            for _, r in readers:
                for etype, code, value in r.read(0.2 if len(readers) > 1 else 0.5):
                    if etype == EV_SYN:
                        continue
                    t = round(clock() - t0, 2)
                    events.append((t, etype, code, value))
                    print(f"  händelse vid {t} s: {event_label(etype, code)} värde {value}", file=out)
            if not readers:
                time.sleep(0.2)
    finally:
        for _, r in readers:
            r.close()
        counter.stop()
    frames, other = counter.frames, list(counter.other)
    print("", file=out)
    print("Detaljer (kopiera och skicka tillbaka):", file=out)
    print(f"  noder: video={entry.path} input={[p for p, _ in inputs]}", file=out)
    print(f"  bilder: {frames}, avvikande storlek: {len(other)}"
          + (f", fel: {counter.error}" if counter.error else ""), file=out)
    for o in other[:10]:
        print(f"  avvikande bild: t={o[0]} s, {o[1]} byte, {o[2]}", file=out)
    for t, etype, code, value in events:
        print(f"  event: t={t} type={etype} code={code} ({event_label(etype, code)}) value={value}", file=out)
    v = verdict(events, frames, len(other), seconds, input_found=bool(inputs), stream_ok=stream_ok)
    print("", file=out)
    print(v, file=out)
    return 0 if v.startswith("PEDALEN FUNGERAR") else 1
