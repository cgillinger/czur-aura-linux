# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
import unittest

from czuraura.stills import Ring, find_still
from helpers import make_still, preview


class FindStillTest(unittest.TestCase):
    def test_clean_frame(self):
        s = make_still(5000)
        self.assertEqual(find_still([s], 5000), s)

    def test_merged_after_preview_data(self):
        s = make_still(6000)
        buf = preview(3000) + s
        self.assertEqual(find_still([buf], 6000), s)

    def test_merged_with_trailing_preview(self):
        s = make_still(6000)
        self.assertEqual(find_still([s + preview(3000)], 6000), s)

    def test_split_from_its_end_is_none(self):
        s = make_still(6000)
        self.assertIsNone(find_still([preview(500) + s[:4000]], 6000))

    def test_two_stills_in_one_buffer(self):
        a, b = make_still(7000, b"\x33"), make_still(4000, b"\x44")
        buf = a + b
        self.assertEqual(find_still([buf], 7000), a)
        self.assertEqual(find_still([buf], 4000), b)

    def test_wrong_size(self):
        s = make_still(5000)
        self.assertIsNone(find_still([s], 5001))
        self.assertIsNone(find_still([s], 4999))
        self.assertIsNone(find_still([s], 0))

    def test_newest_buffer_first(self):
        old = make_still(5000, b"\x01")
        new = make_still(5000, b"\x02")
        self.assertEqual(find_still([old, new], 5000), new)

    def test_marker_without_end_is_skipped(self):
        s = make_still(5000)
        # A false marker earlier in the buffer must not hide the real still.
        buf = b"\xff\xd8\xff\xe1" + b"\x00" * 100 + s
        self.assertEqual(find_still([buf], 5000), s)


class RingTest(unittest.TestCase):
    def test_small_buffers_ignored_and_bounded(self):
        r = Ring(maxlen=3)
        r.add(b"x" * 1000)
        self.assertEqual(r.snapshot(), [])
        for i in range(5):
            r.add(bytes([i]) * 200_001)
        snap = r.snapshot()
        self.assertEqual(len(snap), 3)
        self.assertEqual(snap[-1][0], 4)
        r.clear()
        self.assertEqual(r.snapshot(), [])


if __name__ == "__main__":
    unittest.main()
