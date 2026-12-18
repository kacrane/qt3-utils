"""QT3 Microscope uses only its own code, the hardware drivers and shared
modules, not the standalone apps (so those can move to their own repo),
and the old module names still work for the standalone apps."""
import glob
import importlib
import os
import re
import unittest

import _paths

OLD_APPS = re.compile(r"qt3utils\.applications\.(?!qt3microscope\b)\w+")

# old name -> new name (2026-12-18)
MOVED = {
    "qt3utils.applications.qt3power.superk": "qt3utils.hardware.nkt.superk",
    "qt3utils.applications.qt3power.pm100d": "qt3utils.hardware.thorlabs.pm100d",
    "qt3utils.applications.qt3power.calibration": "qt3utils.powercal.calibration",
    "qt3utils.applications.qt3power.paths": "qt3utils.powercal.paths",
    "qt3utils.applications.qt3_daq_busy_marker": "qt3utils.hardware.nidaq.busy_marker",
    "qt3utils.applications.qt3mirror.config": "qt3utils.hardware.flipper_config",
    "qt3utils.applications.qt3move.microstage.mcl_wrapper": "qt3utils.hardware.mcl.mcl_wrapper",
    "qt3utils.applications.qt3move.microstage.encoderless_wrapper": "qt3utils.hardware.mcl.encoderless_wrapper",
    "qt3utils.applications.qt3scan.application_controller": "qt3utils.scanning.scan_controller",
}
NEEDS = {"qt3utils.powercal.calibration": ("numpy",), "qt3utils.powercal.paths": ("numpy",),
         "qt3utils.hardware.flipper_config": ("yaml",),
         "qt3utils.scanning.scan_controller": ("numpy", "nidaqmx")}


class Layout(unittest.TestCase):
    def test_microscope_does_not_import_the_old_apps(self):
        bad = []
        for path in glob.glob(os.path.join(_paths.APP, "**", "*.*"), recursive=True):
            if not path.endswith((".py", ".yaml")):
                continue
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    code = line.split("#", 1)[0]
                    if OLD_APPS.search(code):
                        bad.append(f"{os.path.relpath(path, _paths.APP)}:{n}: {line.strip()}")
        self.assertEqual(bad, [], "QT3 Microscope still uses a standalone app's module")

    def test_old_names_are_the_moved_modules(self):
        for old, new in MOVED.items():
            if not _paths.have(*NEEDS.get(new, ())):
                continue
            with self.subTest(old=old):
                self.assertIs(importlib.import_module(old), importlib.import_module(new))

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
