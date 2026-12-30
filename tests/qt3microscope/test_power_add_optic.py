"""Power panel: a dichroic added from the app (name and optional vendor curve)."""
import os
import tempfile
import unittest
from pathlib import Path

import _paths

if _paths.have("numpy"):
    from qt3utils.powercal import paths


@unittest.skipUnless(_paths.have("numpy"), "needs numpy")
class AddOptic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.saved = paths.USER_OPTICS_DIR, paths.ADDED_OPTICS_PATH
        paths.USER_OPTICS_DIR, paths.ADDED_OPTICS_PATH = d / "optics", d / "added.json"
        paths._optic_table.cache_clear()

    def tearDown(self):
        paths.USER_OPTICS_DIR, paths.ADDED_OPTICS_PATH = self.saved
        paths._optic_table.cache_clear()
        self.tmp.cleanup()

    def write(self, text):
        f = Path(self.tmp.name) / "curve.csv"
        f.write_text(text)
        return f

    def test_reads_a_vendor_csv_with_headers_and_fractions(self):
        f = self.write("Thorlabs XYZ\nWavelength (nm),% Transmission\n\n600,0.9\n500,0.05\n550,0.5\n")
        wl, t, r = paths.read_curve_file(f, "T")
        self.assertEqual(list(wl), [500, 550, 600])
        self.assertEqual(list(t), [5, 50, 90])
        self.assertEqual(list(r), [95, 50, 10])

    def test_microns_and_two_columns(self):
        f = self.write("0.5\t3\t96\n0.6\t97\t2\n")
        wl, t, r = paths.read_curve_file(f, "T", "R")
        self.assertEqual(list(wl), [500, 600])
        self.assertEqual(list(r), [96, 2])

    def test_added_optic_is_offered_and_used(self):
        f = self.write("500,10\n600,90\n")
        paths.add_optic("Dichroic", "FF560-Di01", paths.read_curve_file(f, "T"))
        model = paths.PathModel({"slots": {"Dichroic": {"options": ["LP03-532RE-25"], "default": "LP03-532RE-25"}},
                                 "detectors": {"PDA100A2": {"modes": {"Dichroic": "reflect"}}}})
        self.assertIn("FF560-Di01", model.slots["Dichroic"]["options"])
        self.assertAlmostEqual(paths.optic_fraction("FF560-Di01", "reflect", "unpolarized", 550), 0.5)
        model.set_installed({"Dichroic": "FF560-Di01"})
        self.assertAlmostEqual(model.transmission("PDA100A2", 500), 0.9)

    def test_no_curve_counts_as_100_percent(self):
        paths.add_optic("Dichroic", "Mystery1")
        self.assertFalse(paths.has_curve("Mystery1"))
        self.assertEqual(paths.load_added_optics(), {"Dichroic": ["Mystery1"]})

    def test_default_config_is_not_changed(self):
        paths.add_optic("Dichroic", "Extra1")
        before = list(paths.DEFAULT_PATH_CONFIG["slots"]["Dichroic"]["options"])
        paths.PathModel(paths.DEFAULT_PATH_CONFIG)
        self.assertEqual(paths.DEFAULT_PATH_CONFIG["slots"]["Dichroic"]["options"], before)

    def test_names(self):
        self.assertIsNone(paths.check_optic_name("FF560-Di01", ["DMLP425"]))
        self.assertIsNotNone(paths.check_optic_name("dmlp425", ["DMLP425"]))
        self.assertIsNotNone(paths.check_optic_name("bad/name", []))
        self.assertIsNotNone(paths.check_optic_name("None", []))


if __name__ == "__main__":
    unittest.main()
