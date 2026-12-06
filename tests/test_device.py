# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import os
import tempfile
import unittest

from czuraura.device import AuraPro, Scan, find_device
from czuraura.errors import DeviceNotFound, ScanIncomplete
from czuraura.stills import Ring
from helpers import FakeClock, FakeXU, make_still, preview

PAGE, LASER = 400_000, 250_100


def make_dev(xu=None, clock=None):
    xu = xu or FakeXU()
    clock = clock or FakeClock()
    ring = Ring()
    dev = AuraPro(xu=xu, ring=ring, stream=False, clock=clock.monotonic,
                  sleep=clock.sleep)
    return dev, xu, ring, clock


class ScanTest(unittest.TestCase):
    def test_ack_only_after_both_stills_found(self):
        dev, xu, ring, _ = make_dev()
        xu.on_capture = (PAGE, LASER)
        page, laser = make_still(PAGE, b"\x01"), make_still(LASER, b"\x02")
        ring.add(preview(300_000) + page)
        ring.add(laser + preview(210_000))
        scan = dev.scan()
        self.assertEqual(scan, Scan(page, laser))
        self.assertEqual(xu.calls, ["capture", "ack"])
        self.assertEqual(ring.snapshot(), [])

    def test_stills_arriving_late(self):
        dev, xu, ring, clock = make_dev()
        xu.on_capture = (PAGE, LASER)
        arrivals = [make_still(PAGE), make_still(LASER)]

        def hook():
            if clock.t > 1 and arrivals:
                ring.add(arrivals.pop(0) + preview(210_000))

        clock.hook = hook
        scan = dev.scan()
        self.assertEqual(len(scan.page), PAGE)
        self.assertEqual(xu.calls, ["capture", "ack"])

    def test_missing_laser_raises_and_does_not_ack(self):
        dev, xu, ring, _ = make_dev()
        xu.on_capture = (PAGE, LASER)
        ring.add(make_still(PAGE) + preview(210_000))
        with self.assertRaises(ScanIncomplete):
            dev.scan(timeout=3)
        self.assertNotIn("ack", xu.calls)
        self.assertEqual(xu._state, 2)  # still pending in the scanner

    def test_missing_page_raises_and_does_not_ack(self):
        dev, xu, ring, _ = make_dev()
        xu.on_capture = (PAGE, LASER)
        ring.add(make_still(LASER) + preview(210_000))
        with self.assertRaises(ScanIncomplete):
            dev.scan(timeout=3)
        self.assertNotIn("ack", xu.calls)

    def test_no_sizes_raises_without_ack(self):
        dev, xu, _, _ = make_dev()
        with self.assertRaises(ScanIncomplete):
            dev.scan(timeout=2)
        self.assertEqual(xu.calls, ["capture"])

    def test_before_ack_failure_prevents_ack(self):
        dev, xu, ring, _ = make_dev()
        xu.on_capture = (PAGE, LASER)
        ring.add(make_still(PAGE))
        ring.add(make_still(LASER))

        def boom(scan):
            raise OSError("disk full")

        with self.assertRaises(OSError):
            dev.scan(before_ack=boom)
        self.assertNotIn("ack", xu.calls)


class PendingTest(unittest.TestCase):
    def test_idle_returns_none(self):
        dev, xu, _, _ = make_dev()
        self.assertIsNone(dev.pending())
        self.assertEqual(xu.calls, [])

    def test_state_without_sizes_returns_none(self):
        dev, xu, _, _ = make_dev()
        xu._state = 2
        self.assertIsNone(dev.pending())

    def test_drain_order_and_acks(self):
        dev, xu, ring, _ = make_dev()
        first = (400_000, 250_100)
        second = (410_000, 250_200)
        xu.show(first)
        xu.queue.append(second)
        stills = {s: make_still(s, bytes([i])) for i, s in enumerate(first + second, 1)}
        got = []
        # The scanner sends the next pair only after the previous ack.
        ring.add(stills[first[0]])
        ring.add(stills[first[1]])
        scan = dev.pending()
        got.append(scan)
        ring.add(stills[second[0]])
        ring.add(stills[second[1]])
        got.append(dev.pending())
        self.assertIsNone(dev.pending())
        self.assertEqual([len(s.page) for s in got], [400_000, 410_000])
        self.assertEqual(xu.calls, ["ack", "ack"])

    def test_pending_incomplete_does_not_ack(self):
        dev, xu, ring, _ = make_dev()
        xu.show((PAGE, LASER))
        ring.add(make_still(PAGE))
        with self.assertRaises(ScanIncomplete):
            dev.pending(timeout=2)
        self.assertEqual(xu.calls, [])


class FakeSource:
    def __init__(self, buffers):
        self.buffers = buffers
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def frames(self, should_stop):
        yield from self.buffers
        while not should_stop():
            import time
            time.sleep(0.01)


class ThreadTest(unittest.TestCase):
    def test_background_thread_feeds_ring(self):
        xu = FakeXU()
        xu.on_capture = (PAGE, LASER)
        src = FakeSource([make_still(PAGE) + preview(210_000), make_still(LASER) + preview(210_000)])
        with AuraPro(xu=xu, frame_source=src) as dev:
            scan = dev.scan(timeout=5)
        self.assertEqual(len(scan.laser), LASER)
        self.assertTrue(src.started and src.stopped)


class FindDeviceTest(unittest.TestCase):
    def build(self, root, nodes):
        sysfs = os.path.join(root, "sys")
        os.makedirs(sysfs)
        for name, (vid, pid) in nodes.items():
            usb = os.path.join(root, "usb", name)
            iface = os.path.join(usb, "iface")
            os.makedirs(iface)
            for fname, val in (("idVendor", vid), ("idProduct", pid)):
                with open(os.path.join(usb, fname), "w") as f:
                    f.write(val + "\n")
            os.makedirs(os.path.join(sysfs, name))
            os.symlink(iface, os.path.join(sysfs, name, "device"))
        return sysfs

    def test_picks_first_matching_capture_node(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = self.build(root, {
                "video0": ("1234", "5678"),
                "video4": ("04fc", "1101"),
                "video5": ("04fc", "1101"),
            })
            # video4 is the metadata node here, video5 captures MJPEG.
            found = find_device(sysfs, "/dev", lambda p: p.endswith("video5"))
            self.assertEqual(found, "/dev/video5")
            found = find_device(sysfs, "/dev", lambda p: True)
            self.assertEqual(found, "/dev/video4")

    def test_not_found(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = self.build(root, {"video0": ("1234", "5678")})
            with self.assertRaises(DeviceNotFound):
                find_device(sysfs, "/dev", lambda p: True)
            with self.assertRaises(DeviceNotFound):
                find_device(os.path.join(root, "missing"), "/dev", lambda p: True)


if __name__ == "__main__":
    unittest.main()


class ExposureSettleTest(unittest.TestCase):
    def test_set_exposure_waits_for_settle(self):
        from czuraura.device import AuraPro
        slept = []
        dev = AuraPro.__new__(AuraPro)
        class XU:
            def __init__(self): self.v = None
            def set_exposure(self, v): self.v = v
        dev.xu = XU(); dev._sleep = slept.append
        dev.set_exposure(4000)
        self.assertEqual(dev.xu.v, 4000)
        self.assertEqual(slept, [AuraPro.EXPOSURE_SETTLE_S])
        dev.set_exposure(0, settle=0)
        self.assertEqual(slept, [AuraPro.EXPOSURE_SETTLE_S])
