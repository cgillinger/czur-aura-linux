# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import io
import json
import os
import struct
import tempfile
import unittest
import uuid

from czuraura import cli, models, probe, uvcdesc
from czuraura.device import DeviceEntry, list_devices
from czuraura.errors import SelectorNotDeclared
from czuraura.xu import ExtensionUnit

OTHER_GUID = uuid.UUID("46394292-0cd0-4ae3-8783-3133f9eaaa3b")


def xu_desc(unit, guid, controls=bytes(4)):
    body = bytes([0x24, 6, unit]) + guid.bytes_le + bytes([8, 1, 1, len(controls)]) + controls + bytes([0])
    return bytes([len(body) + 1]) + body


def interface(num, sub, klass=14):
    return bytes([9, 4, num, 0, 0, klass, sub, 0, 0])


def frame(subtype, w, h):
    return bytes([26, 0x24, subtype, 1, 0]) + struct.pack("<HH", w, h) + bytes(17)


def fmt(subtype):
    return bytes([11, 0x24, subtype, 1, 1, 0, 1, 0, 0, 0, 0])


def build_blob(units, frames_mjpeg=((1536, 1152), (7936, 5952))):
    """Device + config + VideoControl interface with `units` + VideoStreaming with frames."""
    blob = bytes([18, 1]) + bytes(16)
    blob += bytes([9, 2]) + bytes(7)
    blob += interface(0, 1)
    blob += bytes([13, 0x24, 1]) + bytes(10)           # VC header
    for unit, guid in units:
        blob += xu_desc(unit, guid)
    blob += interface(1, 2)
    blob += bytes([13, 0x24, 1]) + bytes(10)           # VS input header
    blob += fmt(6) + b"".join(frame(7, w, h) for w, h in frames_mjpeg)
    blob += bytes([8, 0x24, 3]) + bytes(5)             # still image frame descriptor
    blob += fmt(4) + frame(5, 3840, 2160)              # YUY2: must not count
    return blob


class DescriptorParserTest(unittest.TestCase):
    def test_guid_at_unit_1_with_extra_xu(self):
        parsed = uvcdesc.parse_descriptors(build_blob([(1, uvcdesc.XU_GUID), (2, OTHER_GUID)]))
        self.assertEqual(uvcdesc.find_unit(parsed), 1)
        self.assertEqual(len(parsed.units), 2)

    def test_guid_at_unit_3(self):
        parsed = uvcdesc.parse_descriptors(build_blob([(3, uvcdesc.XU_GUID)]))
        self.assertEqual(uvcdesc.find_unit(parsed), 3)

    def test_guid_byte_order_matches_lsusb(self):
        raw = bytes.fromhex("820661637050ab49b8ccb3855e8d221d")  # as seen in a real descriptor
        self.assertEqual(uuid.UUID(bytes_le=raw), uvcdesc.XU_GUID)

    def test_no_matching_guid(self):
        parsed = uvcdesc.parse_descriptors(build_blob([(2, OTHER_GUID)]))
        self.assertIsNone(uvcdesc.find_unit(parsed))

    def test_only_mjpeg_frames_counted(self):
        parsed = uvcdesc.parse_descriptors(build_blob([(1, uvcdesc.XU_GUID)]))
        self.assertEqual(parsed.mjpeg_frames, ((1536, 1152), (7936, 5952)))

    def test_truncated_and_garbage_do_not_raise(self):
        blob = build_blob([(1, uvcdesc.XU_GUID)])
        for cut in range(0, len(blob), 7):
            uvcdesc.parse_descriptors(blob[:cut])
        uvcdesc.parse_descriptors(b"\x00\x00\xff")
        uvcdesc.parse_descriptors(b"")

    def test_xu_outside_video_control_ignored(self):
        blob = bytes([9, 4, 5, 0, 0, 8, 6, 0, 0]) + xu_desc(9, uvcdesc.XU_GUID)
        self.assertEqual(uvcdesc.parse_descriptors(blob).units, ())


def make_sysfs(root, blob, vid="04fc", pid="6333", serial="SECRET123", iface_no="00"):
    usb = os.path.join(root, "usb", "1-6")
    iface = os.path.join(usb, "1-6:1.0")
    os.makedirs(iface)
    for name, val in (("idVendor", vid), ("idProduct", pid), ("serial", serial)):
        with open(os.path.join(usb, name), "w") as f:
            f.write(val + "\n")
    with open(os.path.join(iface, "bInterfaceNumber"), "w") as f:
        f.write(iface_no + "\n")
    with open(os.path.join(usb, "descriptors"), "wb") as f:
        f.write(blob)
    sysfs = os.path.join(root, "v4l")
    os.makedirs(os.path.join(sysfs, "video4"))
    os.symlink(iface, os.path.join(sysfs, "video4", "device"))
    return sysfs


class NodeLookupTest(unittest.TestCase):
    def test_node_to_unit_by_guid(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID), (2, OTHER_GUID)]))
            info = uvcdesc.inspect_node("/dev/video4", sysfs)
            self.assertEqual((info.vendor, info.product, info.interface), ("04fc", "6333", 0))
            self.assertEqual(uvcdesc.resolve_unit(info, models.model_for("6333")), (1, "guid"))

    def test_aura_falls_back_to_3_when_descriptors_unreadable(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, b"", pid="1101")
            os.remove(os.path.join(root, "usb", "1-6", "descriptors"))
            info = uvcdesc.inspect_node("/dev/video4", sysfs)
            self.assertEqual(uvcdesc.resolve_unit(info, models.model_for("1101")), (3, "fallback"))

    def test_other_model_does_not_guess(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(2, OTHER_GUID)]))
            info = uvcdesc.inspect_node("/dev/video4", sysfs)
            with self.assertRaises(uvcdesc.ExtensionUnitNotFound):
                uvcdesc.resolve_unit(info, models.model_for("6333"))

    def test_missing_node(self):
        info = uvcdesc.inspect_node("/dev/video99", "/nonexistent")
        self.assertIsNone(info.product)

    def test_list_devices_knows_both_models(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID)]))
            got = list_devices(sysfs, "/dev", lambda p: True)
            self.assertEqual([(d.path, d.product_id) for d in got], [("/dev/video4", "6333")])
            self.assertEqual(list_devices(sysfs, "/dev", lambda p: True, products=["1101"]), [])


class ModelTableTest(unittest.TestCase):
    def test_aura_is_unchanged(self):
        m = models.model_for("1101")
        self.assertTrue(m.verified)
        self.assertEqual((m.preview, m.still, m.fallback_unit), ((1536, 1152), (4320, 3240), 3))
        self.assertEqual(m.label, "CZUR Aura Pro")

    def test_6333_is_experimental(self):
        m = models.model_for("6333")
        self.assertFalse(m.verified)
        self.assertIn("experimental, unverified", m.label)
        self.assertIsNone(m.fallback_unit)

    def test_still_size_picks_largest_listed_for_6333(self):
        frames = [(1536, 1152), (7936, 5952), (4000, 3000), (7296, 5472)]
        self.assertEqual(models.still_size(models.model_for("6333"), frames), (7936, 5952))
        self.assertEqual(models.still_size(models.model_for("1101"), frames), (4320, 3240))
        self.assertIsNone(models.still_size(models.model_for("6333"), []))

    def test_unknown(self):
        self.assertIsNone(models.model_for("ffff"))
        self.assertIsNone(models.model_for(None))


class UnitIdTest(unittest.TestCase):
    def test_extension_unit_uses_given_id_and_defaults_to_3(self):
        from czuraura import xu as xumod
        seen = []

        def io(fd, req, q):
            seen.append(q.unit)

        ExtensionUnit(5, ioctl=io, unit=1)._get_len(0x0A)
        ExtensionUnit(5, ioctl=io)._get_len(0x0A)
        self.assertEqual(seen, [1, 3])
        self.assertEqual(xumod.XU_UNIT, 3)


class ReportTest(unittest.TestCase):
    def info(self, **kw):
        base = dict(model=models.model_for("6333"), node="/dev/video2", unit=1, unit_source="guid",
                    state=0, ready=True, sizes=(0, 0), model_string="ET26",
                    frames=[(1536, 1152), (7936, 5952)], still=(7936, 5952))
        base.update(kw)
        return base

    def test_report_lines(self):
        text = probe.format_report(self.info())
        for want in ("experimental, unverified", "04fc:6333", "/dev/video2", "Extension unit:   1",
                     "hittad via GUID", "0x00", "1536x1152, 7936x5952", "Stillbild (förväntad): 7936x5952"):
            self.assertIn(want, text)

    def test_report_fallback_and_failure(self):
        text = probe.format_report(self.info(unit_source="fallback", capture={"ok": False, "error": "boom"}))
        self.assertIn("reservvärde", text)
        self.assertIn("MISSLYCKADES: boom", text)

    def test_report_success_and_no_model(self):
        cap = {"ok": True, "seconds": 2.2, "files": [{"name": "probe_page.jpg", "bytes": 10, "pixels": (4, 3)}]}
        self.assertIn("probe_page.jpg (10 byte, 4x3)", probe.format_report(self.info(capture=cap)))
        text = probe.format_report({"model": None, "other_usb": ["04fc:abcd"]})
        self.assertIn("ingen känd skanner", text)
        self.assertIn("04fc:abcd", text)

    def test_aura_report_has_no_experimental_note(self):
        self.assertNotIn("experimental", probe.format_report(self.info(model=models.model_for("1101"))))


class HelpersTest(unittest.TestCase):
    def test_redaction_in_log(self):
        log = probe.StepLog(probe.Redactor(["SECRET123"]))
        log.add("x", note="serial SECRET123 here")
        text = log.dumps()
        self.assertNotIn("SECRET123", text)
        self.assertIn("<redacted>", text)
        self.assertEqual(json.loads(text)["events"][0]["step"], "x")

    def test_jpeg_size(self):
        sof = b"\xff\xc0\x00\x11\x08" + struct.pack(">HH", 3240, 4320) + bytes(10)
        jpeg = b"\xff\xd8\xff\xe1\x00\x04ab" + sof + b"\xff\xd9"
        self.assertEqual(probe.jpeg_size(jpeg), (4320, 3240))
        self.assertIsNone(probe.jpeg_size(b"\xff\xd8"))


class FakeDev:
    unit, unit_source = 1, "guid"

    def __init__(self, path, stream, xu_class):
        self.entered = (path, stream)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    class _XU:
        def ready(self):
            raise SelectorNotDeclared(0x1B)

        def state(self):
            return 0

        def sizes(self):
            raise OSError(2, "No such file or directory")

        def model(self):
            return "R1800"

    xu = _XU()


class RunProbeTest(unittest.TestCase):
    def test_probe_without_capture_logs_and_hides_serial(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID)]))
            out = io.StringIO()
            logdir = os.path.join(root, "log")
            lister = lambda: [DeviceEntry("/dev/video4", "1-6", "04fc", "6333")]
            code = probe.run_probe(out, None, logdir, lister=lister, sysfs=sysfs, opener=FakeDev)
            self.assertEqual(code, 0)
            self.assertIn("7936x5952", out.getvalue())
            self.assertIn("R1800", out.getvalue())          # optional reads that fail do not abort
            self.assertIn("Redo-flagga:      ej läsbar", out.getvalue())
            self.assertNotIn("SECRET123", out.getvalue())
            (name,) = os.listdir(logdir)
            with open(os.path.join(logdir, name)) as f:
                data = f.read()
            self.assertNotIn("SECRET123", data)
            self.assertIn("mjpeg_frames", data)

    def test_no_scanner(self):
        out = io.StringIO()
        code = probe.run_probe(out, lister=lambda: [])
        self.assertEqual(code, 1)
        self.assertIn("ingen känd skanner", out.getvalue())

    def test_cli_probe_subcommand_wired(self):
        args = cli.build_parser().parse_args(["probe", "--capture", "/tmp/x"])
        self.assertEqual((args.command, args.capture), ("probe", "/tmp/x"))
        out = io.StringIO()
        self.assertEqual(cli.main(["probe"], out=out, lister=lambda: []), 1)


ET26_CONTROLS = bytes.fromhex("04e2df71")
ET26_DECLARED = [0x03, 0x0A, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x17, 0x18, 0x19,
                 0x1D, 0x1E, 0x1F]


class DeclaredSelectorsTest(unittest.TestCase):
    def test_et26_bmcontrols(self):
        got = uvcdesc.declared_selectors(ET26_CONTROLS)
        self.assertEqual(got, ET26_DECLARED)
        self.assertNotIn(0x0B, got)
        self.assertNotIn(0x0D, got)
        self.assertNotIn(0x1B, got)

    def test_parsed_from_descriptor(self):
        parsed = uvcdesc.parse_descriptors(build_blob([(1, uvcdesc.XU_GUID)]))
        self.assertEqual(parsed.units[0].controls, bytes(4))

    def test_blob_controls_roundtrip(self):
        blob = build_blob([(1, uvcdesc.XU_GUID)]).replace(
            xu_desc(1, uvcdesc.XU_GUID), xu_desc(1, uvcdesc.XU_GUID, ET26_CONTROLS))
        u = uvcdesc.parse_descriptors(blob).units[0]
        self.assertEqual(uvcdesc.declared_selectors(u.controls), ET26_DECLARED)

    def test_aura_all_declared(self):
        self.assertEqual(uvcdesc.declared_selectors(b"\xff\xff\xff\xff"), list(range(1, 33)))

    def test_undeclared_selector_never_sent(self):
        sent = []
        unit = ExtensionUnit(5, ioctl=lambda *a: sent.append(a), unit=1, declared=ET26_DECLARED)
        for call in (lambda: unit.get(0x0B, 8), lambda: unit.get(0x1B, 1),
                     lambda: unit.set(0x0D, bytes.fromhex("7a20a900a7"))):
            with self.assertRaises(SelectorNotDeclared):
                call()
        self.assertEqual(sent, [])

    def test_declared_selector_goes_through_and_none_means_unfiltered(self):
        sent = []
        ExtensionUnit(5, ioctl=lambda *a: sent.append(a), unit=1, declared=ET26_DECLARED).get(0x1F, 5)
        self.assertEqual(len(sent), 2)   # GET_LEN + GET_CUR
        sent.clear()
        ExtensionUnit(5, ioctl=lambda *a: sent.append(a)).get(0x0B, 8)
        self.assertEqual(len(sent), 2)

    def test_unverified_model_without_readable_controls_gets_no_selectors(self):
        with tempfile.TemporaryDirectory() as root:
            sysfs = make_sysfs(root, build_blob([(1, uvcdesc.XU_GUID)]).replace(
                bytes([8, 1, 1, 4]), bytes([8, 1, 1, 0])[:4]))
            info = uvcdesc.inspect_node("/dev/video4", sysfs)
            _, _, declared = uvcdesc.resolve_unit_full(info, models.model_for("6333"))
            self.assertEqual(declared, set())


class ExperimentTest(unittest.TestCase):
    def test_one_failing_experiment_does_not_stop_the_next(self):
        log = probe.StepLog()

        def boom():
            raise OSError(16, "busy")

        a = probe.run_experiment("A", boom, log)
        b = probe.run_experiment("B", lambda: {"ok": True, "saved": [(1, 2)]}, log)
        c = probe.run_experiment("C", lambda: (_ for _ in ()).throw(SelectorNotDeclared(0x11)), log)
        self.assertFalse(a["ok"])
        self.assertIn("busy", a["error"])
        self.assertTrue(b["ok"])
        self.assertIn("not declared", c["skipped"])
        self.assertEqual([e["step"] for e in log.events].count("experiment_end"), 3)

    def test_summary(self):
        text = probe.summarize_experiments({
            "A": {"ok": True, "pixels": (7936, 5952)}, "B": {"ok": False, "saved": []},
            "C": {"before": bytes.fromhex("7a2000a7"), "after": bytes.fromhex("7a2001a7")}})
        self.assertEqual(text, "A: bild 7936x5952 sparad / B: ingen stillbild kom / "
                               "C: före 7a20 00 a7, efter 7a20 01 a7")
        text = probe.summarize_experiments({"A": {"ok": False, "error": "x"},
                                            "B": {"skipped": "skipped: selector not declared"},
                                            "C": {"before": None, "after": None}})
        self.assertIn("A: misslyckades (x)", text)
        self.assertIn("B: hoppad över", text)
        self.assertIn("C: ej läsbar", text)


class CaptureOneTest(unittest.TestCase):
    class XU:
        def __init__(self, sizes):
            self.calls, self._sizes = [], sizes

        def state(self):
            return 0

        def capture(self):
            self.calls.append("capture")

        def sizes(self):
            return self._sizes

        def ack(self):
            self.calls.append("ack")

    class Dev:
        def __init__(self, xu, ring):
            self.xu, self.ring = xu, ring

        def _check_stream(self):
            pass

    def run_capture(self, sizes, buffers, out_dir):
        from czuraura.stills import Ring
        ring = Ring(min_size=0)
        for b in buffers:
            ring.add(b)
        dev = self.Dev(self.XU(sizes), ring)
        t = [0.0]

        def clock():
            t[0] += 0.5
            return t[0]

        res = probe.capture_one(dev, probe.StepLog(), out_dir, timeout=20, clock=clock,
                                sleep=lambda s: None)
        return res, dev.xu.calls

    def test_single_picture_saved_then_acked(self):
        from helpers import make_still
        with tempfile.TemporaryDirectory() as d:
            res, calls = self.run_capture((100, 0), [make_still(100)], d)
            self.assertTrue(res["ok"])
            self.assertEqual(calls, ["capture", "ack"])
            self.assertEqual(os.listdir(d), ["probe_page.jpg"])

    def test_missing_still_is_not_acked(self):
        with tempfile.TemporaryDirectory() as d:
            res, calls = self.run_capture((100, 50), [], d)
            self.assertFalse(res["ok"])
            self.assertEqual(calls, ["capture"])


if __name__ == "__main__":
    unittest.main()
