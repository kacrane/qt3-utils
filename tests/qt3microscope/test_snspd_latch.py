"""SNSPD latch check (counters.check_latched) and the fake driver's bias/IV replies."""

import time
import unittest

import _paths  # noqa: F401  (puts src/ on the path)

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False


class _Widget:
    def __init__(self):
        self.calls = []

    def after(self, ms, fn):
        self.calls.append(fn)


@unittest.skipUnless(HAVE_NUMPY, "needs numpy")
class LatchCheck(unittest.TestCase):
    def setUp(self):
        from qt3utils.applications.qt3microscope import counters
        self.c = counters
        counters._latch.update(win=None, zeros=0, live=0, latched=False, dismissed=False)
        self.cfg = {"detector": "SNSPD", "warn_latched": True, "counter": {"class_name": "X", "import_path": "x"}}

    def test_listeners_on_change_only(self):
        seen = []
        self.c.latch_listeners.append(seen.append)
        try:
            w = _Widget()
            self.c.check_latched(w, [0, 0, 0], self.cfg)
            self.c.check_latched(w, [0, 0], self.cfg)
            self.c.check_latched(w, [5] * 25, self.cfg)
            self.assertEqual(seen, [True, False])
        finally:
            self.c.latch_listeners.remove(seen.append)

    def test_off_without_flag(self):
        self.assertFalse(self.c.check_latched(_Widget(), [0, 0, 0, 0], {"detector": "SPCM"}))

    def test_zeros_warn_once_and_clear(self):
        w = _Widget()
        self.assertFalse(self.c.check_latched(w, [120, 0, 0], self.cfg))   # 2 zeros: not yet
        self.assertTrue(self.c.check_latched(w, [0], self.cfg))            # 3rd zero in a row
        self.assertEqual(len(w.calls), 1)                                  # window asked once
        self.assertTrue(self.c.check_latched(w, [0, 0], self.cfg))
        self.assertEqual(len(w.calls), 1)
        self.assertTrue(self.c.check_latched(w, [0, 85], self.cfg))        # one read with counts: not yet
        self.assertFalse(self.c.check_latched(w, [90] * 20, self.cfg))     # counts back for good
        self.assertIsNone(self.c._latch["win"])

    def test_short_bursts_keep_it_open(self):
        """A latched SNSPD's ~0.1 s bursts about once a second (TQLM 2026-12-21)."""
        w = _Widget()
        stream = ([0] * 30 + [60, 70, 65]) * 6  # 30 ms samples: 0.9 s of 0, then 3 with counts
        for i in range(0, len(stream), 5):
            self.c.check_latched(w, stream[i:i + 5], self.cfg)
        self.assertEqual(len(w.calls), 1)      # opened once, never closed and reopened
        self.assertTrue(self.c._latch["latched"])

    def test_dismissed_stays_closed_until_counts(self):
        w = _Widget()
        self.c._latch["dismissed"] = True
        self.assertTrue(self.c.check_latched(w, [0, 0, 0], self.cfg))
        self.assertEqual(w.calls, [])
        self.c.check_latched(w, [5, 6, 7], self.cfg)
        self.assertTrue(self.c._latch["dismissed"])   # a burst is not enough
        self.c.check_latched(w, [5] * 20, self.cfg)
        self.assertFalse(self.c._latch["dismissed"])


@unittest.skipUnless(HAVE_NUMPY, "needs numpy")
class FakeDriverBias(unittest.TestCase):
    def test_set_bias_and_iv_scan(self):
        from qt3utils.tools.fake_websq_server import FakeWebSQ
        from qt3utils.hardware.singlequantum import websq_bias as wb
        srv = FakeWebSQ(counts_port=0, control_port=0).start()
        try:
            h, p = "127.0.0.1", srv.control_port
            self.assertAlmostEqual(wb.set_bias(h, p, 1, 12.30)[0], 12.30)
            for k, v in (("IVScanStart", 10), ("IVScanEnd", 12), ("IVScanIncrement", 1)):
                wb.set_value(h, p, k, v)
            wb.set_period(h, p, 10)
            wb.iv_scan(h, p, True)
            deadline = time.time() + 5
            while wb.request(h, p, "IVScanEnable") and time.time() < deadline:
                time.sleep(0.1)
            iv, ic = wb.iv_history(h, p, 1)
            self.assertEqual([b for b, _ in iv], [10.0, 11.0, 12.0])
            self.assertEqual(len(ic), 3)
            self.assertEqual(wb.request(h, p, "BiasCurrent")[0], 0.0)  # as the real driver leaves it
            back = wb.restore_bias(h, p, [12.3, 27.8, 30.05, 29.3, 26.05, 26.05, 43.05, 41.05])
            self.assertAlmostEqual(back[0], 12.3)
            self.assertAlmostEqual(back[7], 41.05)
        finally:
            srv.close()


@unittest.skipUnless(HAVE_NUMPY, "needs numpy")
class LatchPoint(unittest.TestCase):
    """Image scan: where the counts dropped to 0 (scan.py ImageScanTab._find_latch_point)."""

    def _scan(self, mode):
        import numpy as np
        n = 5
        z = np.full((n, n), np.nan)
        z[0] = [10, 10, 10, 10, 10]
        return {"n_pixels": n, "mode": mode, "id": "001", "data_z": z,
                "data_x": np.arange(n) * 1.0, "data_y": np.arange(n) * 10.0}

    def _find(self, scan, row):
        try:
            from qt3utils.applications.qt3microscope.panels.scan import ImageScanTab
        except Exception as e:  # tkinter/matplotlib missing
            self.skipTest(str(e))
        tab = ImageScanTab.__new__(ImageScanTab)
        return ImageScanTab._find_latch_point(tab, scan, row)

    def test_raster(self):
        s = self._scan("raster")
        s["data_z"][1] = [10, 10, 0, 0, 0]
        s["data_z"][2] = [0, 0, 0, 0, 0]
        self.assertEqual(self._find(s, 2), {"x": 2.0, "y": 10.0, "scan_id": "001"})

    def test_snake_odd_row_backwards(self):
        s = self._scan("snake")
        s["data_z"][1] = [0, 0, 10, 10, 10]  # measured right to left: 0s start at column 1
        self.assertEqual(self._find(s, 1), {"x": 1.0, "y": 10.0, "scan_id": "001"})


if __name__ == "__main__":
    unittest.main()
