# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import errno
import os
import tempfile
import threading
import time
import unittest

from czuraura import DeviceGone, StreamLost, __version__
from czuraura.device import AuraPro, list_devices, find_device
from czuraura.errors import DeviceNotFound
from czuraura.stills import iter_jpegs, jpeg_end, last_preview_span
from helpers import FakeClock, FakeXU, make_still, real_jpeg


class JpegWalkTest(unittest.TestCase):
    def test_end_of_plain_frame(self):
        f = real_jpeg(1000)
        self.assertEqual(jpeg_end(f, 0), len(f))

    def test_exif_thumbnail_does_not_end_the_frame(self):
        f = real_jpeg(1000, exif=True)
        self.assertEqual(jpeg_end(f, 0), len(f))

    def test_truncated_is_none(self):
        f = real_jpeg(1000)
        for cut in (3, 10, len(f) // 2, len(f) - 1):
            self.assertIsNone(jpeg_end(f[:cut], 0), cut)

    def test_garbage_is_none(self):
        self.assertIsNone(jpeg_end(b"\xff\xd8\xff\x00\x00\x00\x00", 0))

    def test_merged_frames(self):
        a, b = real_jpeg(500), real_jpeg(900)
        spans = list(iter_jpegs(b"junk" + a + b))
        self.assertEqual([(s, e) for s, e, _ in spans], [(4, 4 + len(a)), (4 + len(a), 4 + len(a) + len(b))])

    def test_last_preview_skips_stills(self):
        p1, p2, still = real_jpeg(500), real_jpeg(600), real_jpeg(800, exif=True)
        buf = p1 + p2 + still
        self.assertEqual(last_preview_span(buf), (len(p1), len(p1) + len(p2)))
        self.assertIsNone(last_preview_span(still))

    def test_preview_after_a_still(self):
        still, p = real_jpeg(800, exif=True), real_jpeg(500)
        buf = still + p
        self.assertEqual(last_preview_span(buf), (len(still), len(buf)))

    def test_cut_off_last_frame_keeps_previous(self):
        p1, p2 = real_jpeg(500), real_jpeg(600)
        buf = p1 + p2[:-10]
        self.assertEqual(last_preview_span(buf), (0, len(p1)))

    def test_continuation_of_a_still_has_no_frame(self):
        still = real_jpeg(5000, exif=True)
        self.assertIsNone(last_preview_span(still[2500:]))


def make_dev(clock=None):
    clock = clock or FakeClock()
    dev = AuraPro(xu=FakeXU(), stream=False, clock=clock.monotonic, sleep=clock.sleep)
    return dev, clock


class PreviewTapTest(unittest.TestCase):
    def test_none_before_any_frame(self):
        dev, _ = make_dev()
        self.assertIsNone(dev.latest_preview())
        self.assertIsNone(dev.latest_preview_frame())
        self.assertIsNone(dev.last_frame_at)

    def test_latest_frame_and_timestamp(self):
        dev, clock = make_dev()
        a, b = real_jpeg(500), real_jpeg(700)
        clock.t = 10.0
        dev._tap(a)
        clock.t = 10.2
        dev._tap(b)
        frame = dev.latest_preview_frame()
        self.assertEqual(frame.data, b)
        self.assertEqual(frame.timestamp, 10.2)
        self.assertEqual(frame.sequence, 2)
        self.assertEqual(dev.last_frame_at, 10.2)
        self.assertIs(frame.data, b)  # a whole-buffer frame is not copied

    def test_merged_buffer_gives_last_frame(self):
        dev, _ = make_dev()
        a, b = real_jpeg(500), real_jpeg(700)
        dev._tap(a + b)
        self.assertEqual(dev.latest_preview(), b)

    def test_still_buffer_falls_back_to_older_preview(self):
        dev, clock = make_dev()
        p = real_jpeg(500)
        clock.t = 1.0
        dev._tap(p)
        clock.t = 2.0
        dev._tap(real_jpeg(3000, exif=True))
        frame = dev.latest_preview_frame()
        self.assertEqual(frame.data, p)
        self.assertEqual(frame.timestamp, 1.0)  # the age is visible

    def test_tap_is_bounded(self):
        dev, _ = make_dev()
        for _ in range(20):
            dev._tap(real_jpeg(300))
        self.assertEqual(len(dev._recent), AuraPro.PREVIEW_BUFFERS)
        dev.latest_preview()
        self.assertLessEqual(len(dev._spans), AuraPro.PREVIEW_BUFFERS)

    def test_does_not_disturb_the_ring(self):
        # Stills larger than the ring minimum still reach the ring and find_still.
        from czuraura.stills import Ring
        xu, ring = FakeXU(), Ring()
        dev = AuraPro(xu=xu, ring=ring, stream=False)
        big = make_still(400_000)
        ring.add(big)
        dev._tap(big)
        self.assertEqual(ring.snapshot(), [big])
        self.assertIsNone(dev.latest_preview())  # a fake still has no JPEG structure


class LiveSource:
    """A frame source that yields what the test feeds it."""

    def __init__(self):
        self.q = []
        self.fail = None
        self.finish = False
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def frames(self, should_stop):
        while not should_stop():
            if self.fail:
                raise self.fail
            if self.finish:
                return
            if self.q:
                yield self.q.pop(0)
            else:
                time.sleep(0.005)


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


class HealthTest(unittest.TestCase):
    def run_dev(self, src, exists=lambda p: True, clock=None):
        clock = clock or FakeClock()
        dev = AuraPro("/dev/video9", xu=FakeXU(), frame_source=src, clock=clock.monotonic,
                      exists=exists)
        return dev, clock

    def test_pump_feeds_the_tap(self):
        src = LiveSource()
        dev, _ = self.run_dev(src)
        with dev:
            src.q.append(real_jpeg(400))
            self.assertTrue(wait_for(lambda: dev.latest_preview() is not None))
            self.assertTrue(dev.health().ok)
            dev.check_stream()

    def test_silence_is_detected(self):
        src = LiveSource()
        dev, clock = self.run_dev(src)
        with dev:
            src.q.append(real_jpeg(400))
            wait_for(lambda: dev.last_frame_at is not None)
            clock.t += 1.0
            dev.check_stream()
            clock.t += 5.0
            h = dev.health()
            self.assertFalse(h.ok)
            self.assertEqual(h.reason, "silent")
            with self.assertRaises(StreamLost) as cm:
                dev.check_stream()
            self.assertEqual(cm.exception.reason, "silent")
            clock.t += 0.0
            dev.check_stream(max_silence=60)  # a custom limit

    def test_never_any_frame_is_silent_after_the_limit(self):
        src = LiveSource()
        dev, clock = self.run_dev(src)
        with dev:
            dev.check_stream()
            clock.t += AuraPro.SILENCE_LIMIT_S + 1
            with self.assertRaises(StreamLost):
                dev.check_stream()

    def test_stream_error_unplug(self):
        src = LiveSource()
        dev, _ = self.run_dev(src)
        with dev:
            src.fail = OSError(errno.ENODEV, "No such device")
            self.assertTrue(wait_for(lambda: dev._error is not None))
            with self.assertRaises(DeviceGone) as cm:
                dev.check_stream()
            self.assertEqual(cm.exception.reason, "device_gone")
            self.assertEqual(dev.health().reason, "device_gone")

    def test_other_error_is_stream_lost(self):
        src = LiveSource()
        dev, _ = self.run_dev(src)
        with dev:
            src.fail = ValueError("boom")
            self.assertTrue(wait_for(lambda: dev._error is not None))
            with self.assertRaises(StreamLost) as cm:
                dev.check_stream()
            self.assertNotIsInstance(cm.exception, DeviceGone)
            self.assertEqual(cm.exception.reason, "error")

    def test_node_disappears_while_frames_flow(self):
        src = LiveSource()
        present = {"v": True}
        dev, _ = self.run_dev(src, exists=lambda p: present["v"])
        with dev:
            src.q.append(real_jpeg(400))
            wait_for(lambda: dev.last_frame_at is not None)
            dev.check_stream()
            present["v"] = False
            self.assertFalse(dev.health().device_present)
            with self.assertRaises(DeviceGone):
                dev.check_stream()

    def test_source_ending_by_itself(self):
        src = LiveSource()
        dev, _ = self.run_dev(src)
        with dev:
            src.finish = True
            self.assertTrue(wait_for(lambda: dev._ended))
            with self.assertRaises(StreamLost) as cm:
                dev.check_stream()
            self.assertEqual(cm.exception.reason, "ended")

    def test_old_scan_behaviour_unchanged_when_source_ends(self):
        src = LiveSource()
        dev, _ = self.run_dev(src)
        with dev:
            src.finish = True
            wait_for(lambda: dev._ended)
            dev._check_stream()  # the internal check used by scan() does not raise

    def test_no_stream_mode_is_never_dead(self):
        dev, clock = make_dev()
        clock.t = 1000
        dev.check_stream()
        self.assertEqual(dev.health().reason, "not_streaming")


class ListDevicesTest(unittest.TestCase):
    def build(self, root, nodes):
        sysfs = os.path.join(root, "sys")
        os.makedirs(sysfs)
        for name, (vid, pid, bus) in nodes.items():
            usb = os.path.join(root, "usb", bus)
            iface = os.path.join(usb, bus + ":1.0")
            os.makedirs(iface, exist_ok=True)
            for fname, val in (("idVendor", vid), ("idProduct", pid)):
                with open(os.path.join(usb, fname), "w") as f:
                    f.write(val + "\n")
            os.makedirs(os.path.join(sysfs, name))
            os.symlink(iface, os.path.join(sysfs, name, "device"))
        return sysfs

    def test_lists_every_matching_node_with_bus_path(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = self.build(root, {
                "video0": ("1234", "5678", "1-1"),
                "video4": ("04fc", "1101", "1-3.2"),
                "video5": ("04fc", "1101", "1-3.2"),
                "video10": ("04fc", "1101", "2-1"),
            })
            got = list_devices(sysfs, "/dev", lambda p: not p.endswith("video5"))
            self.assertEqual([(d.path, d.usb_path) for d in got],
                             [("/dev/video4", "1-3.2"), ("/dev/video10", "2-1")])
            self.assertEqual(find_device(sysfs, "/dev", lambda p: True), "/dev/video4")

    def test_empty_and_missing(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(list_devices(os.path.join(root, "missing"), "/dev", lambda p: True), [])
            sysfs = self.build(root, {"video0": ("1234", "5678", "1-1")})
            self.assertEqual(list_devices(sysfs, "/dev", lambda p: True), [])
            with self.assertRaises(DeviceNotFound):
                find_device(sysfs, "/dev", lambda p: True)


class VersionTest(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "0.2.0")
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "pyproject.toml")) as f:
            self.assertIn('version = "0.2.0"', f.read())


if __name__ == "__main__":
    unittest.main()
