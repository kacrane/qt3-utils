"""QT3 Microscope uses only its own code, the hardware drivers and shared
modules. The standalone apps moved to qt3-utils-standaloneapps (2026-12-18):
nothing in qt3-utils may refer to them any more."""
import glob
import os
import re
import unittest

import _paths

OLD_APPS = re.compile(r"qt3utils\.applications\.(?!qt3microscope\b)\w+")
GONE = ("qt3chromatune", "qt3home", "qt3mirror", "qt3move", "qt3pb", "qt3power", "qt3santec",
        "qt3scan", "qt3scope", "controllers", "piezo_daq_lock.py", "qt3_daq_busy_marker.py")


class Layout(unittest.TestCase):
    def test_nothing_refers_to_the_standalone_apps(self):
        bad = []
        for path in glob.glob(os.path.join(_paths.SRC, "qt3utils", "**", "*.*"), recursive=True):
            if not path.endswith((".py", ".yaml")):
                continue
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    code = line.split("#", 1)[0]
                    if OLD_APPS.search(code):
                        bad.append(f"{os.path.relpath(path, _paths.SRC)}:{n}: {line.strip()}")
        self.assertEqual(bad, [], "a standalone app's module is still used")

    def test_standalone_apps_are_gone(self):
        apps = os.path.join(_paths.SRC, "qt3utils", "applications")
        # A leftover folder holding only __pycache__ (git rm leaves those) is fine.
        left = [g for g in GONE if glob.glob(os.path.join(apps, g, "**", "*.py"), recursive=True)
                or (g.endswith(".py") and os.path.exists(os.path.join(apps, g)))]
        self.assertEqual(left, [])

    def test_optics_curves_moved_with_paths(self):
        folder = os.path.join(_paths.SRC, "qt3utils", "powercal", "optics")
        self.assertTrue(glob.glob(os.path.join(folder, "*.csv")))

    @unittest.skipUnless(_paths.have("numpy"), "needs numpy")
    def test_power_sweep_lists(self):
        from qt3utils.powercal.sweep_lists import parse_number_list, parse_wavelength_list
        self.assertEqual(parse_wavelength_list("500-600:50, 800"), [500, 550, 600, 800])
        self.assertEqual(parse_number_list("0.5, 1"), [0.5, 1.0])
        with self.assertRaises(ValueError):
            parse_number_list("0")


if __name__ == "__main__":
    unittest.main()
