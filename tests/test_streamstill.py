# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import errno
import threading
import time
import unittest

from czuraura import DeviceGone, StreamLost
from czuraura.device import AuraPro
from czuraura.errors import CzurError, ScanIncomplete
from czuraura.models import MODELS, model_for, stream_still_products
from czuraura.streamstill import StreamStillScanner, classify_buffer
from helpers import FakeClock, sof_jpeg

PREVIEW = (192, 144)
STILL = (864, 648)


def preview_frame(n=0):
    return sof_jpeg(*PREVIEW, entropy=400 + n)


def big_frame(n=0):
    return sof_jpeg(*STILL, entropy=6000 + n)


class ClassifyTest(unittest.TestCase):
    def kinds(self, buf):
        return [e.kind for e in classify_buffer(buf, PREVIEW)]

    def test_preview_and_still_by_sof_not_by_size(self):
        self.assertEqual(self.kinds(preview_frame()), ["preview"])
        self.assertEqual(self.kinds(big_frame()), ["still"])
        # a preview-sized picture with a lot of data is still a preview
        self.assertEqual(self.kinds(sof_jpeg(*PREVIEW, entropy=50_000)), ["preview"])
        # and a big picture with little data is a still
        self.assertEqual(self.kinds(sof_jpeg(*STILL, entropy=40)), ["still"])

    def test_dimensions_are_reported(self):
        ev = classify_buffer(big_frame(), PREVIEW, 5.0, 3)[0]
        self.assertEqual((ev.width, ev.height, ev.timestamp, ev.sequence), (*STILL, 5.0, 3))

    def test_merged_buffer(self):
        self.assertEqual(self.kinds(preview_frame(1) + big_frame() + preview_frame(2)),
                         ["preview", "still", "preview"])

    def test_cut_off_still_is_bad_still(self):
        self.assertEqual(self.kinds(big_frame()[:-500]), ["bad_still"])
        self.assertEqual(self.kinds(preview_frame() + big_frame()[:3000]), ["preview", "bad_still"])

    def test_cut_off_or_corrupt_preview_gives_nothing(self):
        self.assertEqual(self.kinds(preview_frame()[:-50]), [])
        self.assertEqual(self.kinds(b"\xff\xd8\xff\x00\x00\x00\x00"), [])
        self.assertEqual(self.kinds(b"garbage"), [])
        self.assertEqual(self.kinds(b""), [])

    def test_header_cut_before_sof_gives_nothing(self):
        self.assertEqual(self.kinds(big_frame()[:12]), [])


class FakeSource:
    """A scripted frame source: `script` is a list of buffers; frames() hands them out and then waits."""

    def __init__(self, script, hold=True, on_stop=None):
        self.script = list(script)
        self.hold = hold
        self.started = self.stopped = False
        self.on_stop = on_stop
        self.fail_start = None

    def start(self):
        if self.fail_start:
            raise self.fail_start
        self.started = True

    def stop(self):
        self.stopped = True
        if self.on_stop:
            self.on_stop()

    def frames(self, should_stop):
        while not should_stop():
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                yield item
            elif self.hold:
                time.sleep(0.005)
            else:
                return


class Factory:
    """open_source(w, h): records sizes; the preview source can be fed live."""

    def __init__(self, still_script=None):
        self.sizes = []
        self.preview_sources = []
        self.still_script = still_script if still_script is not None else []
        self.still_sources = []

    def __call__(self, w, h):
        self.sizes.append((w, h))
        if (w, h) == PREVIEW:
            src = FakeSource([])
            self.preview_sources.append(src)
            return src
        src = FakeSource(self.still_script, hold=False)
        self.still_sources.append(src)
        return src

    def feed(self, *bufs):
        self.preview_sources[-1].script.extend(bufs)


def wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def make(factory, **kw):
    return StreamStillScanner(open_source=factory, preview_size=PREVIEW, still_size=STILL, **kw)


class ThreadedTest(unittest.TestCase):
    def test_pedal_still_is_detected_inside_the_preview(self):
        f = Factory()
        with make(f) as sc:
            f.feed(preview_frame(1), preview_frame(2), big_frame(), preview_frame(3))
            self.assertTrue(wait(lambda: sc.peek_still() is not None))
            ev = sc.peek_still()
            self.assertEqual((ev.kind, ev.width, ev.height), ("still", *STILL))
            self.assertTrue(wait(lambda: sc.latest_preview() is not None and sc.latest_preview().sequence >= 4))
            self.assertEqual(sc.latest_preview().kind, "preview")
            sc.drop_still()
            self.assertIsNone(sc.peek_still())
        self.assertTrue(f.preview_sources[0].stopped)

    def test_a_cut_off_still_is_reported_not_swallowed(self):
        f = Factory()
        with make(f) as sc:
            f.feed(big_frame()[:-100], preview_frame())
            self.assertTrue(wait(lambda: sc.peek_still() is not None))
            self.assertEqual(sc.peek_still().kind, "bad_still")

    def test_open_failure_is_raised_by_start(self):
        class Busy(Factory):
            def __call__(self, w, h):
                s = super().__call__(w, h)
                s.fail_start = CzurError("busy")
                return s
        sc = make(Busy())
        with self.assertRaises(CzurError):
            sc.start()

    def test_take_still_drops_two_returns_third_and_restores_the_preview(self):
        f = Factory(still_script=[big_frame(1), big_frame(2), big_frame(3), big_frame(4)])
        with make(f) as sc:
            ev = sc.take_still()
            self.assertEqual((ev.kind, ev.width, ev.height), ("still", *STILL))
            self.assertEqual(ev.data, big_frame(3))
            self.assertEqual(f.sizes, [PREVIEW, STILL, PREVIEW])
            self.assertTrue(f.still_sources[0].stopped)
            self.assertTrue(wait(lambda: f.preview_sources[1].started))
            f.feed(preview_frame(9))
            self.assertTrue(wait(lambda: sc.latest_preview() is not None and sc.latest_preview().data == preview_frame(9)))
            sc.check()
            self.assertIsNone(sc.peek_still())          # frames read in still mode are not pedal presses

    def test_take_still_skips_a_corrupt_third_frame(self):
        f = Factory(still_script=[big_frame(1), big_frame(2), big_frame(3)[:-9], big_frame(4)])
        with make(f) as sc:
            self.assertEqual(sc.take_still().data, big_frame(4))

    def test_take_still_fails_and_still_restores_the_preview(self):
        f = Factory(still_script=[big_frame(1), big_frame(2)])
        with make(f) as sc:
            with self.assertRaises(ScanIncomplete):
                sc.take_still(timeout=0.1)
            self.assertTrue(wait(lambda: len(f.preview_sources) == 2 and f.preview_sources[1].started))
            self.assertTrue(f.still_sources[0].stopped)
            sc.check()

    def test_check_does_not_complain_during_take_still(self):
        clock = FakeClock()
        f = Factory()
        seen = []

        class Slow(FakeSource):
            def frames(inner, should_stop):
                clock.t += 60                     # a long full-size capture
                try:
                    sc.check()
                except Exception as exc:          # noqa: BLE001
                    seen.append(exc)
                yield from super().frames(should_stop)

        orig = f.__call__

        def factory(w, h):
            if (w, h) == STILL:
                s = Slow([big_frame(1), big_frame(2), big_frame(3)], hold=False)
                f.sizes.append((w, h))
                return s
            return orig(w, h)
        sc = make(factory, clock=clock.monotonic)
        with sc:
            sc.take_still(timeout=1e9)
        self.assertEqual(seen, [])

    def test_stream_errors_become_czuraura_errors(self):
        f = Factory()
        with make(f, exists=lambda p: True) as sc:
            f.preview_sources[0].script.append(OSError(errno.ENODEV, "gone"))
            self.assertTrue(wait(lambda: sc._error is not None))
            with self.assertRaises(DeviceGone):
                sc.check()

    def test_silence_is_detected(self):
        clock = FakeClock()
        f = Factory()
        with make(f, clock=clock.monotonic) as sc:
            f.feed(preview_frame())
            self.assertTrue(wait(lambda: sc.latest_preview() is not None))
            sc.check()
            clock.t += 6
            with self.assertRaises(StreamLost):
                sc.check()


class EventsTest(unittest.TestCase):
    def test_preview_iterator_yields_previews_and_records_stills(self):
        f = Factory()
        src_frames = [preview_frame(1), big_frame(), preview_frame(2)]

        def factory(w, h):
            s = FakeSource(src_frames, hold=False)
            return s
        sc = StreamStillScanner(open_source=factory, preview_size=PREVIEW, still_size=STILL)
        out = list(sc.preview())
        self.assertEqual(out, [preview_frame(1), preview_frame(2)])
        self.assertEqual(sc.peek_still().kind, "still")


class ModelTest(unittest.TestCase):
    def test_family_table(self):
        self.assertEqual(stream_still_products(), ["6333"])
        self.assertEqual(model_for("1101").family, "xu")
        self.assertEqual(MODELS["6333"].family, "stream-still")

    def test_aura_class_refuses_the_stream_still_family(self):
        import os
        import tempfile
        # A fake sysfs for /dev/video9 of 04fc:6333; the refusal comes before anything is opened as XU.
        with tempfile.TemporaryDirectory() as d:
            usb = os.path.join(d, "usb", "1-2")
            iface = os.path.join(usb, "1-2:1.1")
            os.makedirs(iface)
            os.makedirs(os.path.join(d, "v4l", "video9"))
            for name, val in (("idVendor", "04fc"), ("idProduct", "6333")):
                with open(os.path.join(usb, name), "w") as fh:
                    fh.write(val + "\n")
            os.symlink(iface, os.path.join(d, "v4l", "video9", "device"))
            opened = []
            real_open = os.open
            os.open = lambda *a, **k: (opened.append(a), real_open(os.devnull, os.O_RDWR))[1]
            try:
                with self.assertRaises(CzurError):
                    AuraPro("/dev/video9", sysfs=os.path.join(d, "v4l")).__enter__()
            finally:
                os.open = real_open


if __name__ == "__main__":
    unittest.main()
