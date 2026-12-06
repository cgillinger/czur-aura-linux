# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import io
import os
import tempfile
import unittest

from czuraura import cli
from czuraura.device import Scan
from czuraura.errors import DeviceNotFound, ScanIncomplete


def touch(directory, name, data=b"old"):
    with open(os.path.join(directory, name), "wb") as f:
        f.write(data)


class NumberingTest(unittest.TestCase):
    def test_empty_and_missing_directory(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(cli.next_number(d), 1)
            self.assertEqual(cli.next_number(os.path.join(d, "nope")), 1)

    def test_continues_after_highest(self):
        with tempfile.TemporaryDirectory() as d:
            touch(d, "page_0001.jpg")
            touch(d, "laser_0001.jpg")
            touch(d, "page_0007.jpg")
            touch(d, "notes.txt")
            self.assertEqual(cli.next_number(d), 8)

    def test_save_never_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            touch(d, "page_0001.jpg", b"keep")
            page, laser = cli.save_scan(Scan(b"P", b"L"), d)
            self.assertEqual(os.path.basename(page), "page_0002.jpg")
            self.assertEqual(os.path.basename(laser), "laser_0002.jpg")
            with open(os.path.join(d, "page_0001.jpg"), "rb") as f:
                self.assertEqual(f.read(), b"keep")

    def test_stray_laser_file_also_blocks_number(self):
        with tempfile.TemporaryDirectory() as d:
            touch(d, "laser_0003.jpg")
            page, _ = cli.save_scan(Scan(b"P", b"L"), d)
            self.assertEqual(os.path.basename(page), "page_0004.jpg")


class FakeDev:
    """Pending queue + scan(), mimicking AuraPro's before_ack contract."""

    def __init__(self, queued=0, scan_error=None):
        self.queue = [Scan(b"q%d" % i, b"l%d" % i) for i in range(queued)]
        self.events = []
        self.scan_error = scan_error
        self.pending_calls = 0
        self.on_idle = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def set_exposure(self, v):
        self.events.append(("exposure", v))

    def pending(self, before_ack=None):
        self.pending_calls += 1
        if not self.queue:
            if self.on_idle:
                self.on_idle(self)
            return None
        scan = self.queue[0]
        if before_ack:
            before_ack(scan)
        self.queue.pop(0)
        self.events.append("ack")
        return scan

    def scan(self, before_ack=None):
        if self.scan_error:
            raise self.scan_error
        scan = Scan(b"new", b"newlaser")
        before_ack(scan)
        self.events.append("ack")
        return scan

    def status(self):
        return {"device": "/dev/video4", "ready": True, "state": 0,
                "sizes": (0, 0), "model": "ET14R"}


def run(argv, dev):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, opener=lambda stream: dev, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


class CommandTest(unittest.TestCase):
    def test_scan_saves_queued_first_then_new(self):
        with tempfile.TemporaryDirectory() as d:
            dev = FakeDev(queued=2)
            code, out, _ = run(["scan", "--out", d, "--exposure", "1500"], dev)
            self.assertEqual(code, 0)
            self.assertEqual(sorted(os.listdir(d)), [
                "laser_0001.jpg", "laser_0002.jpg", "laser_0003.jpg",
                "page_0001.jpg", "page_0002.jpg", "page_0003.jpg"])
            with open(os.path.join(d, "page_0001.jpg"), "rb") as f:
                self.assertEqual(f.read(), b"q0")
            with open(os.path.join(d, "page_0003.jpg"), "rb") as f:
                self.assertEqual(f.read(), b"new")
            self.assertEqual(dev.events[0], ("exposure", 1500))

    def test_scan_incomplete_message_and_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            code, _, err = run(["scan", "--out", d], FakeDev(scan_error=ScanIncomplete("laser missing")))
            self.assertEqual(code, 1)
            self.assertIn("not acknowledged", err)
            self.assertEqual(os.listdir(d), [])

    def test_device_not_found_message(self):
        def opener(stream):
            raise DeviceNotFound()
        err = io.StringIO()
        code = cli.main(["status"], opener=opener, out=io.StringIO(), err=err)
        self.assertEqual(code, 1)
        self.assertIn("long-press the knob", err.getvalue())

    def test_status(self):
        code, out, _ = run(["status"], FakeDev())
        self.assertEqual(code, 0)
        self.assertIn("ET14R", out)
        self.assertIn("idle", out)

    def test_pedal_saves_queue_first_then_waits(self):
        with tempfile.TemporaryDirectory() as d:
            dev = FakeDev(queued=2)
            presses = []

            def on_idle(dev):
                # First idle poll is the end of the drain; next ones are the loop.
                presses.append(1)
                if len(presses) == 2:
                    dev.queue.append(Scan(b"pedal", b"pedallaser"))
                if len(presses) >= 4:
                    raise KeyboardInterrupt

            dev.on_idle = on_idle
            code, out, _ = run(["pedal", "--out", d], dev)
            self.assertEqual(code, 0)
            self.assertIn("2 queued scan(s) saved", out)
            self.assertEqual(len([n for n in os.listdir(d) if n.startswith("page_")]), 3)
            with open(os.path.join(d, "page_0003.jpg"), "rb") as f:
                self.assertEqual(f.read(), b"pedal")
            self.assertEqual(dev.events.count("ack"), 3)

    def test_pedal_incomplete_is_warning_not_exit(self):
        with tempfile.TemporaryDirectory() as d:
            dev = FakeDev()
            calls = []

            def pending(before_ack=None):
                calls.append(1)
                if len(calls) == 2:
                    raise ScanIncomplete("page still not found")
                if len(calls) >= 4:
                    raise KeyboardInterrupt
                return None

            dev.pending = pending
            code, out, err = run(["pedal", "--out", d], dev)
            self.assertEqual(code, 0)
            self.assertIn("warning", err)


class DevicesTest(unittest.TestCase):
    def test_lists_and_exit_codes(self):
        from czuraura.device import DeviceEntry
        out = io.StringIO()
        code = cli.main(["devices"], out=out, lister=lambda: [DeviceEntry("/dev/video4", "1-3.2")])
        self.assertEqual(code, 0)
        self.assertIn("/dev/video4", out.getvalue())
        self.assertIn("1-3.2", out.getvalue())
        out = io.StringIO()
        self.assertEqual(cli.main(["devices"], out=out, lister=lambda: []), 1)
        self.assertIn("no scanner found", out.getvalue())


if __name__ == "__main__":
    unittest.main()
