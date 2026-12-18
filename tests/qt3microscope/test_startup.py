"""Open the whole window with each setup profile (no hardware needed).

Each run is a separate process with HOME set to a throwaway folder, so the
real ~/.qt3utils settings are never read or changed. Hardware that isn't
there just shows as not connected; what this catches is a panel or tab that
fails to build (a typo, a bad import, a profile the code no longer reads)."""
import os
import subprocess
import sys
import tempfile
import unittest

import _paths

HAVE = _paths.have("tkinter", "yaml", "numpy", "scipy", "matplotlib")
SKIP = os.environ.get("QT3_SKIP_GUI_TESTS")

# Drawer panels each profile must build even with no hardware attached.
EXPECTED = {"VQLM": {"scope", "laser", "flippers", "power", "stage", "superk", "log"},
            "TQLM": {"scope", "santec", "flippers", "power", "stage", "superk", "log"}}


def tk_display_ok():
    try:
        import tkinter
        r = tkinter.Tk()
        r.destroy()
        return True
    except Exception:
        return False


@unittest.skipIf(SKIP, "QT3_SKIP_GUI_TESTS is set")
@unittest.skipUnless(HAVE, "needs tkinter, PyYAML, numpy, scipy and matplotlib")
class Startup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not tk_display_ok():
            raise unittest.SkipTest("no screen for Tk")

    def run_setup(self, setup):
        here = os.path.dirname(os.path.abspath(__file__))
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, USERPROFILE=home)
            proc = subprocess.run([sys.executable, os.path.join(here, "_startup_child.py"), setup],
                                  cwd=here, env=env, capture_output=True, text=True, timeout=120)
            files = os.listdir(os.path.join(home, ".qt3utils")) if os.path.isdir(
                os.path.join(home, ".qt3utils")) else []
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out[-3000:])
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("PANELS")), None)
        self.assertIsNotNone(line, out[-3000:])
        built = set(line.split()[1:])
        self.assertTrue(EXPECTED[setup] <= built, f"missing panels: {EXPECTED[setup] - built}")
        failed = next(ln for ln in proc.stdout.splitlines() if ln.startswith("FAILED")).split()[1:]
        self.assertEqual(failed, [], "panels that could not start")
        self.assertIn(f"qt3microscope_window_{setup}.json", files)  # window state saved on quit

    def test_vqlm(self):
        self.run_setup("VQLM")

    def test_tqlm(self):
        self.run_setup("TQLM")


if __name__ == "__main__":
    unittest.main()
