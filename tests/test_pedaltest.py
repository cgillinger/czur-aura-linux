# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import io
import os
import struct
import tempfile
import unittest

from czuraura import pedaltest as pt
from czuraura.device import DeviceEntry
from test_probe import build_blob, make_sysfs
from czuraura import uvcdesc


def raw_event(etype, code, value):
    return struct.pack(pt.EVENT_FORMAT, 1, 2, etype, code, value)


class LookupTest(unittest.TestCase):
    def test_finds_event_under_interface(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID)]))
            idir = os.path.join(root, "usb", "1-6", "1-6:1.0", "input", "input30")
            os.makedirs(os.path.join(idir, "event14"))
            os.makedirs(os.path.join(idir, "power"))
            with open(os.path.join(idir, "name"), "w") as f:
                f.write("QHD CAMERA: CZUR\\n".replace("\\n", "\n"))
            usb = os.path.join(root, "usb", "1-6")
            self.assertEqual(pt.find_input_devices(usb, "/dev/input"),
                             [("/dev/input/event14", "QHD CAMERA: CZUR")])

    def test_none_found(self):
        with tempfile.TemporaryDirectory() as root:
            make_sysfs(root, b"")
            self.assertEqual(pt.find_input_devices(os.path.join(root, "usb", "1-6")), [])
            self.assertEqual(pt.find_input_devices(None), [])
            self.assertEqual(pt.find_input_devices("/nonexistent"), [])


class ParseAndVerdictTest(unittest.TestCase):
    def test_parse_events(self):
        data = raw_event(1, 212, 1) + raw_event(0, 0, 0) + b"\x00\x01"   # trailing partial record
        self.assertEqual(pt.parse_events(data), [(1, 212, 1), (0, 0, 0)])
        self.assertEqual(pt.event_label(1, 212), "KEY_CAMERA")
        self.assertEqual(pt.event_label(1, 999), "KEY_999")

    def test_verdicts(self):
        presses = [(1.0, 1, 212, 1), (1.1, 1, 212, 0), (5.0, 1, 212, 1), (9.0, 1, 212, 1)]
        self.assertEqual(pt.verdict(presses, 900, 0, 30),
                         "PEDALEN FUNGERAR: 3 tryck uppfattades (KEY_CAMERA)")
        none = pt.verdict([], 410, 0, 30)
        self.assertEqual(none, "INGEN PEDALSIGNAL: inget kom från skannerns knapp på 30 s "
                               "(bilder i strömmen: 410)")
        self.assertIn("strömmen startade inte", pt.verdict([], 0, 0, 30, stream_ok=False))
        self.assertIn("hittade ingen knappenhet", pt.verdict([], 5, 0, 30, input_found=False))
        self.assertTrue(pt.verdict([(1, 1, 212, 0)], 5, 0, 30).startswith("OKLAR"))


class FakeReader:
    def __init__(self, path):
        self.batches = [[(1, 212, 1), (0, 0, 0)], [], [(1, 212, 0)], [(1, 212, 1)]]

    def read(self, timeout):
        return self.batches.pop(0) if self.batches else []

    def close(self):
        pass


class FakeCounter:
    def __init__(self, path, size):
        self.frames, self.other, self.error = 120, [(3.0, 900000, (4320, 3240))], None

    def start(self):
        pass

    def stop(self):
        pass


class RunTest(unittest.TestCase):
    lister = staticmethod(lambda: [DeviceEntry("/dev/video4", "1-6", "04fc", "6333")])

    def sysfs(self, root):
        sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID)]))
        os.makedirs(os.path.join(root, "usb", "1-6", "1-6:1.0", "input", "input30", "event14"))
        return sysfs

    def test_permission_message_and_code_2(self):
        def deny(path):
            raise PermissionError(13, "denied")
        with tempfile.TemporaryDirectory() as root:
            out = io.StringIO()
            code = pt.run_pedal_test(out, 1, lister=self.lister, sysfs=self.sysfs(root),
                                     reader_factory=deny, counter_factory=FakeCounter)
        self.assertEqual(code, 2)
        self.assertIn("med sudo framför", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_full_run_with_fakes(self):
        t = [0.0]

        def clock():
            t[0] += 0.3
            return t[0]
        with tempfile.TemporaryDirectory() as root:
            out = io.StringIO()
            code = pt.run_pedal_test(out, 3, lister=self.lister, sysfs=self.sysfs(root),
                                     reader_factory=FakeReader, counter_factory=FakeCounter, clock=clock)
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Trampa på pedalen 2–3 gånger nu (3 sekunder)", text)
        self.assertIn("PEDALEN FUNGERAR: 2 tryck uppfattades (KEY_CAMERA)", text)
        self.assertIn("avvikande bild", text)

    def test_no_scanner(self):
        out = io.StringIO()
        self.assertEqual(pt.run_pedal_test(out, 1, lister=lambda: []), 1)


if __name__ == "__main__":
    unittest.main()
