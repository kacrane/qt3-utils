"""Power calibration: points that don't fit the others are flagged before Save.

Data: the 532 nm PDA100A2 (20 dB) calibration of 2026-12-30, where two points
read while the power was still changing pulled the plain fit 8% low."""
import unittest

import _paths

if _paths.have("numpy"):
    from qt3utils.powercal.calibration import CalibrationPoint, DetectorCalibration

POINTS_532 = [  # (mW, V)
    (0, 0.01441), (1.5946, 0.22544), (1.5943, 0.22600), (1.0953, 0.09793), (0.8227, 0.12361),
    (1.1582, 0.16819), (1.337, 0.16537), (0.272, 0.05056), (0.095111, 0.02701), (0.044116, 0.02020),
    (0.017948, 0.01678), (0.0081411, 0.01549), (0.0029551, 0.01481), (0.00076351, 0.01451),
    (0.00019059, 0.01444),
]


def det(points, wl=532.0):
    return DetectorCalibration(name="PDA100A2", points=[
        CalibrationPoint(wavelength_nm=wl, power_mw=p, voltage_v=v) for p, v in points])


@unittest.skipUnless(_paths.have("numpy"), "needs numpy")
class Outliers(unittest.TestCase):
    def test_flags_the_two_bad_points(self):
        out = det(POINTS_532).outliers_by_wavelength()
        self.assertEqual(list(out), [532.0])
        k, offset, dev = out[532.0]
        self.assertEqual(sorted(dev), [3, 6])  # 1.0953 mW and 1.337 mW
        self.assertAlmostEqual(dev[3], -0.42, delta=0.02)
        self.assertAlmostEqual(dev[6], -0.15, delta=0.02)
        self.assertAlmostEqual(k, 0.1326, delta=0.0005)
        self.assertAlmostEqual(offset, 0.0144, delta=0.0003)

    def test_good_points_pass(self):
        good = [pv for i, pv in enumerate(POINTS_532) if i not in (3, 6)]
        self.assertEqual(det(good).outliers_by_wavelength(), {})

    def test_too_few_points_to_judge(self):
        self.assertEqual(det([(0, 0.0144), (1.0, 0.147), (1.5, 0.15)]).outliers_by_wavelength(), {})

    def test_wavelengths_judged_apart(self):
        d = det(POINTS_532)
        d.points += det([(0, 0.010), (0.5, 0.060), (1.0, 0.110), (1.5, 0.160)], wl=700.0).points
        self.assertEqual(list(d.outliers_by_wavelength()), [532.0])


if __name__ == "__main__":
    unittest.main()
