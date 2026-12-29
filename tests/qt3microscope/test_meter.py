"""Tools > Power meter: scale helpers and the shared readings."""
import time
import unittest

import _paths  # noqa: F401

from qt3utils.applications.qt3microscope.readings import Readings

try:
    from qt3utils.applications.qt3microscope.panels import meter
except ImportError:  # no tkinter
    meter = None


@unittest.skipIf(meter is None, "tkinter is not installed")
class TestScale(unittest.TestCase):
    def test_nice_full_scale(self):
        self.assertEqual(meter.nice_full_scale(3.71), 5.0)
        self.assertEqual(meter.nice_full_scale(5.0), 5.0)
        self.assertEqual(meter.nice_full_scale(182000), 200000)
        self.assertAlmostEqual(meter.nice_full_scale(0.0042), 0.005)
        self.assertEqual(meter.nice_full_scale(0), 1.0)

    def test_display_unit(self):
        self.assertEqual(meter.display_unit("mW", 0.005), (1e-3, "µW"))
        self.assertEqual(meter.display_unit("mW", 5.0), (1.0, "mW"))
        self.assertEqual(meter.display_unit("cts/s", 200000), (1e3, "kcts/s"))
        self.assertEqual(meter.display_unit("cts/s", 2e6), (1e6, "Mcts/s"))

    def test_ticks(self):
        majors, _ = meter.major_ticks(5.0)
        self.assertEqual(majors, [0, 1, 2, 3, 4, 5])
        majors, _ = meter.major_ticks(200.0)
        self.assertEqual(majors, [0, 50, 100, 150, 200])


class TestReadings(unittest.TestCase):
    def test_average_and_unit_change(self):
        r = Readings()
        r.declare("scope", "Scope: SPCM", "cts/s")
        t = time.time()
        r.publish("scope", [100.0, 200.0, 300.0], times=[t - 1.0, t - 0.5, t])
        src = r.get("scope")
        self.assertEqual(src.average(0), 300.0)
        self.assertEqual(src.average(0.6), 250.0)
        self.assertEqual(src.average(5), 200.0)
        r.publish("scope", [0.5], unit="V", label="Scope: PDA10CS2")
        self.assertEqual(src.unit, "V")
        self.assertEqual(src.label, "Scope: PDA10CS2")
        self.assertEqual(src.average(5), 0.5)  # the counts were cleared

    def test_note_without_values(self):
        r = Readings()
        r.declare("power:X", "Power: X", "mW")
        r.publish("power:X", [], note="WL in: the lasers are blocked")
        self.assertEqual(r.get("power:X").note, "WL in: the lasers are blocked")
        self.assertIsNone(r.get("power:X").average(1))

    def test_unknown_source_ignored(self):
        Readings().publish("nope", [1.0])


if __name__ == "__main__":
    unittest.main()
