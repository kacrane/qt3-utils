"""Critical current from an SNSPD IV scan (panels/snspd_fit.py)."""

import random
import unittest

import _paths  # noqa: F401

from qt3utils.applications.qt3microscope.panels.snspd_fit import critical_current, counts_half_max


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


if __name__ == "__main__":
    unittest.main()
