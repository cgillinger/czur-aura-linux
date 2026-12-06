# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Command line interface: czuraura status | devices | probe | scan | pedal."""

import argparse
import os
import re
import sys
import time

from .device import AuraPro, list_devices
from .errors import CzurError, ScanIncomplete
from .pedaltest import run_pedal_test
from .probe import run_probe

_NAME = re.compile(r"(?:page|laser)_(\d+)\.jpg")


def next_number(directory):
    """Next free scan number: one above the highest existing page_/laser_ number."""
    highest = 0
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return 1
    for name in names:
        m = _NAME.fullmatch(name)
        if m:
            highest = max(highest, int(m.group(1)))
    return highest + 1


def save_scan(scan, directory):
    """Write page_NNNN.jpg and laser_NNNN.jpg without overwriting anything.

    Returns the two paths. The files are flushed to disk before returning.
    """
    os.makedirs(directory, exist_ok=True)
    number = next_number(directory)
    while True:
        page = os.path.join(directory, f"page_{number:04d}.jpg")
        laser = os.path.join(directory, f"laser_{number:04d}.jpg")
        if os.path.exists(page) or os.path.exists(laser):
            number += 1
            continue
        try:
            for path, data in ((page, scan.page), (laser, scan.laser)):
                with open(path, "xb") as f:  # "x": fail rather than overwrite
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
        except FileExistsError:
            number += 1
            continue
        return page, laser


def _saver(directory, out):
    def save(scan):
        page, laser = save_scan(scan, directory)
        print(f"saved {page} and {laser}", file=out)
    return save


def drain(dev, directory, out):
    """Save every queued scan (never discards one). Returns how many."""
    count = 0
    save = _saver(directory, out)
    while dev.pending(before_ack=save) is not None:
        count += 1
    return count


def run_status(dev, out):
    st = dev.status()
    print(f"device: {st['device']}", file=out)
    print(f"model:  {st['model']}", file=out)
    print(f"ready:  {'yes' if st['ready'] else 'no'}", file=out)
    print(f"state:  0x{st['state']:02x} ({'idle' if st['state'] == 0 else 'scan pending'})", file=out)
    print(f"sizes:  page {st['sizes'][0]}, laser {st['sizes'][1]}", file=out)


def run_scan(dev, directory, exposure, out):
    if exposure is not None:
        dev.set_exposure(exposure)
    queued = drain(dev, directory, out)  # a queued pair would otherwise be mistaken for ours
    if queued:
        print(f"{queued} queued scan(s) were saved first", file=out)
    dev.scan(before_ack=_saver(directory, out))


def run_pedal(dev, directory, exposure, out, err, sleep=time.sleep):
    if exposure is not None:
        dev.set_exposure(exposure)
    queued = drain(dev, directory, out)
    print(f"{queued} queued scan(s) saved", file=out)
    print("waiting for pedal presses (Ctrl-C to stop)", file=out)
    save = _saver(directory, out)
    try:
        while True:
            try:
                dev.pending(before_ack=save)
            except ScanIncomplete as exc:
                print(f"czuraura: warning: {exc}", file=err)
            sleep(0.5)
    except KeyboardInterrupt:
        print("stopped", file=out)


def build_parser():
    p = argparse.ArgumentParser(prog="czuraura", description="CZUR Aura Pro scanner driver")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show scanner state")
    sub.add_parser("devices", help="list the scanners found (opens each node briefly to query it; does not stream)")
    sub.add_parser("pedal-test", help="listen 30 s for the pedal/button of the scanner (needs sudo for "
                                      "the input device; sends no scanner commands, writes no files)")
    pp = sub.add_parser("probe", help="test kit: show model, unit and sizes; with --capture take one "
                                      "picture and write a log (experimental models: see README)")
    pp.add_argument("--capture", metavar="DIR",
                    help="take ONE picture and save it (and the log) in DIR")
    pp.add_argument("--experiments", action="store_true",
                    help="with --capture: run the plain-UVC / vendor-capture experiments on any model")
    pp.add_argument("--log-dir", metavar="DIR", help="where to write the JSON log (default: the --capture folder)")
    for name, help_ in (("scan", "capture one page + laser pair"),
                        ("pedal", "save queued scans, then save every pedal scan")):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--out", default=".", metavar="DIR", help="output directory (default: .)")
        sp.add_argument("--exposure", type=int, metavar="N",
                        help="exposure 0..4000 (higher = darker; clamped)")
    return p


def run_devices(out, lister=list_devices):
    devices = lister()
    for d in devices:
        print(f"{d.path}  usb {d.vendor_id}:{d.product_id}  bus {d.usb_path}", file=out)
    if not devices:
        print("no scanner found", file=out)
    return 0 if devices else 1


def main(argv=None, *, opener=None, out=None, err=None, lister=list_devices):
    out = out or sys.stdout
    err = err or sys.stderr
    opener = opener or (lambda stream: AuraPro(stream=stream))
    args = build_parser().parse_args(argv)
    if args.command == "devices":
        return run_devices(out, lister)
    if args.command == "pedal-test":
        return run_pedal_test(out)
    if args.command == "probe":
        return run_probe(out, args.capture, args.log_dir or args.capture, lister=lister,
                         experiments=True if args.experiments else None)
    try:
        # status only needs the extension unit, so it works while the camera is in use.
        with opener(args.command != "status") as dev:
            if args.command == "status":
                run_status(dev, out)
            elif args.command == "scan":
                run_scan(dev, args.out, args.exposure, out)
            else:
                run_pedal(dev, args.out, args.exposure, out, err)
    except CzurError as exc:
        print(f"czuraura: {exc}", file=err)
        return 1
    except OSError as exc:
        print(f"czuraura: {exc}", file=err)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
