# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import ctypes
import unittest

from czuraura import v4l2


class LayoutTest(unittest.TestCase):
    def test_struct_sizes_64bit(self):
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_format), 208)
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_requestbuffers), 20)
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_buffer), 88)
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_capability), 104)
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_fmtdesc), 64)
        self.assertEqual(ctypes.sizeof(v4l2.v4l2_pix_format), 48)

    def test_field_offsets(self):
        self.assertEqual(v4l2.v4l2_format.fmt.offset, 8)
        self.assertEqual(v4l2.v4l2_buffer.timestamp.offset, 24)
        self.assertEqual(v4l2.v4l2_buffer.m.offset, 64)
        self.assertEqual(v4l2.v4l2_buffer.length.offset, 72)

    def test_ioctl_numbers(self):
        self.assertEqual(v4l2.VIDIOC_QUERYCAP, 0x80685600)
        self.assertEqual(v4l2.VIDIOC_S_FMT, 0xC0D05605)
        self.assertEqual(v4l2.VIDIOC_REQBUFS, 0xC0145608)
        self.assertEqual(v4l2.VIDIOC_QUERYBUF, 0xC0585609)
        self.assertEqual(v4l2.VIDIOC_QBUF, 0xC058560F)
        self.assertEqual(v4l2.VIDIOC_DQBUF, 0xC0585611)
        self.assertEqual(v4l2.VIDIOC_STREAMON, 0x40045612)
        self.assertEqual(v4l2.VIDIOC_STREAMOFF, 0x40045613)

    def test_fourcc(self):
        self.assertEqual(v4l2.V4L2_PIX_FMT_MJPEG, 0x47504A4D)


if __name__ == "__main__":
    unittest.main()
