"""Image scan rows read with a photodiode (panels/scan_photodiode.py), with a
stand-in for NI-DAQmx so no DAQ is needed."""
import unittest

import _paths

HAVE = _paths.have("numpy", "nidaqmx")
if HAVE:
    import numpy as np
    from qt3utils.applications.qt3microscope.panels.scan_photodiode import (
        photodiode_row, pixel_means, row_timing)


class _Chans:
    def __init__(self, task):
        self.task = task

    def add_ao_voltage_chan(self, name):
        self.task.kind, self.task.chan = "ao", name

    def add_ai_voltage_chan(self, name, min_val=-10.0, max_val=10.0):
        self.task.kind, self.task.chan = "ai", name


class _Timing:
    def __init__(self, task):
        self.task = task

    def cfg_samp_clk_timing(self, rate, source=None, sample_mode=None, samps_per_chan=None):
        self.task.rate, self.task.source, self.task.n = rate, source, samps_per_chan


class FakeDaq:
    """Records the tasks; the AI 'reads' the AO waveform as the photodiode signal
    (signal = 2 * written volts), so pixels must line up with positions."""

    def __init__(self):
        self.tasks = []
        daq = self

        class Task:
            def __init__(self):
                self.ao_channels = self.ai_channels = _Chans(self)
                self.timing = _Timing(self)
                self.started = False
                self.closed = False
                daq.tasks.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.closed = True

            def write(self, data, auto_start=True):
                daq.wave = list(data)

            def start(self):
                self.started = True

            def read(self, number_of_samples_per_channel, timeout):
                return [2.0 * v for v in daq.wave][:number_of_samples_per_channel]

            def wait_until_done(self, timeout):
                pass

        self.Task = Task


class FakePositioner:
    device_name, write_channel = "Dev1", "ao0"

    def __init__(self):
        self.released = False
        self.last_write_value = None
        self._last_position_microns = None

    def _microns_to_volts(self, um):
        return um / 8.0 + 5.0

    def validate_value(self, v):
        if not 0 <= v <= 10:
            raise ValueError(v)

    def release(self):
        self.released = True


@unittest.skipUnless(HAVE, "needs numpy and nidaqmx")
class RowTiming(unittest.TestCase):
    def test_pixel_lasts_its_time(self):
        per, rate = row_timing(80, 0.0125)
        self.assertAlmostEqual(per / rate, 0.0125)
        self.assertEqual(per, 250)

    def test_long_pixels_capped(self):
        per, rate = row_timing(80, 1.0)
        self.assertLessEqual(per * 80, 1_000_000)
        self.assertAlmostEqual(per / rate, 1.0)

    def test_too_short(self):
        with self.assertRaises(ValueError):
            row_timing(10, 1e-7)

    def test_means_skip_settle(self):
        data = [0, 10, 10, 10, 1, 3, 3, 3]
        np.testing.assert_allclose(pixel_means(data, 2, 4), [7.5, 2.5])
        np.testing.assert_allclose(pixel_means(data, 2, 4, settle_fraction=0.25), [10, 3])


@unittest.skipUnless(HAVE, "needs numpy and nidaqmx")
class PhotodiodeRow(unittest.TestCase):
    def test_row(self):
        daq, pos = FakeDaq(), FakePositioner()
        positions = np.linspace(-8, 8, 5)
        row = photodiode_row(pos, positions, 0.001, "Dev1", "ai1", nidaqmx_module=daq)
        np.testing.assert_allclose(row, 2 * (positions / 8 + 5))
        ao, ai = daq.tasks
        self.assertEqual((ao.kind, ao.chan), ("ao", "Dev1/ao0"))
        self.assertEqual((ai.kind, ai.chan, ai.source), ("ai", "Dev1/ai1", "/Dev1/ao/SampleClock"))
        self.assertEqual(ao.n, ai.n)
        self.assertTrue(pos.released and ao.closed and ai.closed)
        self.assertEqual(pos._last_position_microns, 8.0)
        self.assertAlmostEqual(pos.last_write_value, 6.0)

    def test_out_of_range_refused_before_any_task(self):
        daq, pos = FakeDaq(), FakePositioner()
        with self.assertRaises(ValueError):
            photodiode_row(pos, [0, 100], 0.001, "Dev1", "ai1", nidaqmx_module=daq)
        self.assertEqual(daq.tasks, [])


if __name__ == "__main__":
    unittest.main()
