"""Scan range and Optimize's peak fitting (panels/scan_fit.py)."""
import unittest

import _paths

HAVE = _paths.have("numpy", "scipy")
if HAVE:
    import numpy as np
    from qt3utils.applications.qt3microscope.panels.scan_fit import (
        centered_range, gaussian_peak, peak_window)


def gauss(x, a, x0, s):
    return a * np.exp(-(x - x0) ** 2 / (2 * s ** 2))


@unittest.skipUnless(HAVE, "needs numpy and scipy")
class CenteredRange(unittest.TestCase):
    def test_inside(self):
        self.assertEqual(centered_range(0.0, 10.0, -40, 40), (-5.0, 5.0, 0.0))

    def test_shifted_at_low_end(self):
        self.assertEqual(centered_range(-38.0, 10.0, -40, 40), (-40.0, -30.0, -35.0))

    def test_shifted_at_high_end(self):
        self.assertEqual(centered_range(39.0, 10.0, -40, 40), (30.0, 40.0, 35.0))


@unittest.skipUnless(HAVE, "needs numpy and scipy")
class PeakFit(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(1)
        self.x = np.linspace(-5, 5, 61)

    def noisy(self, y):
        return y + self.rng.normal(0, 30, y.size) + 1000

    def test_single_peak_center(self):
        y = self.noisy(gauss(self.x, 20000, 1.2, 0.6))
        center, fitted = gaussian_peak(self.x, y, 0.0, -5, 5)
        self.assertTrue(fitted)
        self.assertAlmostEqual(center, 1.2, delta=0.05)

    def test_reversed_scan_direction(self):
        y = self.noisy(gauss(self.x, 20000, -0.8, 0.6))
        center, fitted = gaussian_peak(self.x[::-1], y[::-1], 0.0, -5, 5)
        self.assertTrue(fitted)
        self.assertAlmostEqual(center, -0.8, delta=0.05)

    def test_two_separate_peaks_goes_to_higher(self):
        y = self.noisy(gauss(self.x, 12000, -2.5, 0.4) + gauss(self.x, 20000, 2.0, 0.4))
        i0, i1, ip, n = peak_window(self.x, y)
        self.assertEqual(n, 2)
        self.assertGreater(self.x[i0], -2.5)  # the window leaves the lower peak out
        center, fitted = gaussian_peak(self.x, y, 0.0, -5, 5)
        self.assertAlmostEqual(center, 2.0, delta=0.1)

    def test_two_overlapping_peaks_goes_to_taller(self):
        y = self.noisy(gauss(self.x, 12000, -0.5, 0.5) + gauss(self.x, 20000, 0.6, 0.5))
        center, fitted = gaussian_peak(self.x, y, 0.0, -5, 5)
        self.assertTrue(fitted)
        self.assertGreater(center, 0.3)  # not the midpoint a single Gaussian settles on

    def test_center_stays_in_limits(self):
        y = self.noisy(gauss(self.x, 20000, 1.2, 0.6))
        center, _ = gaussian_peak(self.x, y, 0.0, -5, 0.5)
        self.assertLessEqual(center, 0.5)

    def test_no_data_returns_start(self):
        self.assertEqual(gaussian_peak(self.x, np.full(self.x.size, np.nan), 0.7, -5, 5), (0.7, False))


if __name__ == "__main__":
    unittest.main()
