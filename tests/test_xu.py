# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import ctypes
import struct
import unittest

from czuraura import xu


class PayloadTest(unittest.TestCase):
    def test_exact_payloads(self):
        self.assertEqual(xu.PAYLOAD_CAPTURE, bytes([0x7A, 0x10, 0xA9, 0x00]))
        self.assertEqual(xu.PAYLOAD_ACK, bytes([0x7A, 0x20, 0xA9, 0x00, 0xA7]))
        self.assertEqual(xu.exposure_payload(2000), bytes([0x7A, 0x30, 0xB9, 0xD0, 0x07]))

    def test_exposure_clamped(self):
        self.assertEqual(xu.exposure_payload(-5), bytes.fromhex("7a30b90000"))
        self.assertEqual(xu.exposure_payload(99999), bytes.fromhex("7a30b9a00f"))
        self.assertEqual(xu.exposure_payload(4000), bytes.fromhex("7a30b9a00f"))

    def test_sizes_parsing(self):
        self.assertEqual(xu.parse_sizes(struct.pack("<II", 1_500_000, 80_000)),
                         (1_500_000, 80_000))
        self.assertEqual(xu.parse_sizes(bytes(8)), (0, 0))
        with self.assertRaises(ValueError):
            xu.parse_sizes(bytes(4))

    def test_query_struct_and_number(self):
        self.assertEqual(ctypes.sizeof(xu.uvc_xu_control_query), 16)
        self.assertEqual(xu.UVCIOC_CTRL_QUERY, 0xC0107521)
        self.assertEqual((xu.UVC_SET_CUR, xu.UVC_GET_CUR, xu.UVC_GET_LEN), (0x01, 0x81, 0x85))


class FakeIoctl:
    """Plays the kernel side of UVCIOC_CTRL_QUERY."""

    def __init__(self, replies=None):
        self.replies = replies or {}
        self.log = []  # (unit, selector, query, data)

    def __call__(self, fd, request, q):
        assert request == xu.UVCIOC_CTRL_QUERY
        data = ctypes.string_at(q.data, q.size)
        self.log.append((q.unit, q.selector, q.query, data))
        if q.query == xu.UVC_GET_LEN:
            ctypes.memmove(q.data, struct.pack("<H", 4), 2)
        elif q.query == xu.UVC_GET_CUR:
            reply = self.replies[q.selector]
            ctypes.memmove(q.data, reply, q.size)
        return 0


class ExtensionUnitTest(unittest.TestCase):
    def test_get_len_precedes_each_call_and_unit_is_3(self):
        io = FakeIoctl({0x0A: bytes([2, 0, 0, 0])})
        unit = xu.ExtensionUnit(5, ioctl=io)
        self.assertEqual(unit.state(), 2)
        self.assertEqual([(l[0], l[1], l[2]) for l in io.log],
                         [(3, 0x0A, 0x85), (3, 0x0A, 0x81)])

    def test_capture_ack_exposure_bytes_on_the_wire(self):
        io = FakeIoctl()
        unit = xu.ExtensionUnit(5, ioctl=io)
        unit.capture()
        unit.ack()
        unit.set_exposure(2000)
        sets = [(l[1], l[3]) for l in io.log if l[2] == xu.UVC_SET_CUR]
        self.assertEqual(sets, [
            (0x0A, bytes.fromhex("7a10a900")),
            (0x0D, bytes.fromhex("7a20a900a7")),
            (0x0F, bytes.fromhex("7a30b9d007")),
        ])

    def test_replies(self):
        io = FakeIoctl({0x0B: struct.pack("<II", 10, 20), 0x1B: b"\x01",
                        0x1F: b"ET14R"})
        unit = xu.ExtensionUnit(5, ioctl=io)
        self.assertEqual(unit.sizes(), (10, 20))
        self.assertTrue(unit.ready())
        self.assertEqual(unit.model(), "ET14R")

    def test_forbidden_selectors_never_reach_the_device(self):
        io = FakeIoctl()
        unit = xu.ExtensionUnit(5, ioctl=io)
        for sel in (0x18, 0x19, 0x0E, 0x12, 0x1D, 0x1E, 0x14):
            with self.assertRaises(ValueError):
                unit.set(sel, bytes.fromhex("7a900000a7"))
        with self.assertRaises(ValueError):
            unit.set(0x0F, bytes.fromhex("7a1064023c"))
        with self.assertRaises(ValueError):
            unit.set(0x0F, bytes.fromhex("7a30b9ffff"))  # exposure above 4000
        with self.assertRaises(ValueError):
            unit.get(0x18, 4096)
        self.assertEqual(io.log, [])


if __name__ == "__main__":
    unittest.main()
