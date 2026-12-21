"""Critical current from an SNSPD IV scan (panels/snspd_fit.py)."""

import random
import unittest

import _paths  # noqa: F401

from qt3utils.applications.qt3microscope.panels.snspd_fit import critical_current, counts_half_max, counts_shape, suggested_range, zoom_range


def _scan(ic_ua=None, top=25.0, step=0.1, seed=1):
    rnd = random.Random(seed)
    iv, ic = [], []
    b = 0.0
    while b <= top + 1e-9:
        switched = ic_ua is not None and b >= ic_ua
        iv.append((b, (0.8 if switched else 0.0002 * b) + rnd.gauss(0, 0.002)))
        rate = 0.0 if switched else 200.0 / (1.0 + 2.718281828 ** (-(b - 11.0) / 0.8))
        ic.append((b, max(0.0, rate + rnd.gauss(0, 8) if rate else 0.0)))
        b = round(b + step, 6)
    return iv, ic


class CriticalCurrent(unittest.TestCase):
    def test_switch_in_voltage(self):
        iv, ic = _scan(ic_ua=17.0)
        r = critical_current(iv, ic)
        self.assertEqual(r["how"], "voltage")
        self.assertAlmostEqual(r["ic"], 16.95, places=6)
        self.assertAlmostEqual(r["err"], 0.05, places=6)

    def test_counts_only(self):
        _iv, ic = _scan(ic_ua=17.0)
        r = critical_current([], ic)
        self.assertEqual(r["how"], "counts")
        self.assertAlmostEqual(r["ic"], 16.95, places=6)

    def test_no_switch_like_tqlm_channel_1(self):
        iv, ic = _scan(ic_ua=None)  # 2026-12-18: no switch up to 25 µA
        r = critical_current(iv, ic)
        self.assertIsNone(r["ic"])
        self.assertAlmostEqual(r["max_bias"], 25.0)

    def test_half_plateau(self):
        _iv, ic = _scan(ic_ua=None)
        half = counts_half_max(ic)
        if half is None:
            self.skipTest("needs numpy and scipy")
        self.assertAlmostEqual(half, 11.0, delta=0.2)

    def test_shape_plateau(self):
        iv, ic = _scan(ic_ua=17.0)
        r = critical_current(iv, ic)
        sh = counts_shape(ic, r["ic"])
        self.assertTrue(sh["plateau"])
        self.assertAlmostEqual(sh["onset"], 8.4, delta=1.0)
        lo_s, hi_s = suggested_range(r, sh)
        self.assertAlmostEqual(hi_s, 16.1, places=6)          # 95 % of 16.95, on the 0.05 grid
        self.assertAlmostEqual(lo_s, sh["x90"], delta=0.05)  # plateau reached
        lo, hi = zoom_range(r, sh, 0.0, 25.0)
        self.assertLess(lo, sh["onset"])
        self.assertGreater(hi, r["ic"])

    def test_shape_exponential_strong_signal(self):
        # like the driver manual's strong-signal plot: exponential right up to the switch at 9.5 µA
        pts = [(round(0.2 * i, 6), 0.0 if 0.2 * i >= 9.5 else 9000 * 2.718281828 ** (0.2 * i - 9.5))
               for i in range(101)]
        iv = [(x, 2.0 if x >= 9.5 else 0.0) for x, _ in pts]
        r = critical_current(iv, pts)
        self.assertAlmostEqual(r["ic"], 9.5, delta=0.11)
        sh = counts_shape(pts, r["ic"])
        self.assertFalse(sh["plateau"])
        self.assertIsNotNone(sh["onset"])
        self.assertGreater(sh["onset"], 4.0)
        self.assertLess(sh["onset"], 9.5)
        lo_s, hi_s = suggested_range(r, sh)
        self.assertAlmostEqual(lo_s, round(0.85 * r["ic"] / 0.05) * 0.05, places=6)
        self.assertLess(hi_s, r["ic"])


if __name__ == "__main__":
    unittest.main()
