"""
Image scan rows read with a photodiode on the NI DAQ (Kendall, 2026-12-21).

The Image scan tab's Detector dropdown (under Image settings) can pick a
photodiode behind the flip mirrors (TQLM: the PDA10CS2 on Dev1/ai1, the
santec_sweep: detector with path: photodiode) instead of the photon counter.

A photon counter row moves the piezo and reads the counter pixel by pixel
in software. A photodiode row is one hardware-timed DAQ job instead: an
analog output task steps the scan axis through the row (each pixel's
voltage held for its pixel time) and an analog input task on the same
sample clock records the photodiode, so the row takes its set time and no
more. Each pixel is the mean voltage over its pixel time (optionally after
dropping the first settle_fraction of it while the piezo moves).

No Tk here, so the tests can run it with a stand-in nidaqmx.
"""

import logging

import numpy as np

logger = logging.getLogger(__name__)

TARGET_RATE_HZ = 20000.0  # analog in/out sample rate aimed for
MAX_RATE_HZ = 250000.0    # a USB-6343 does 500 kS/s in, ~900 kS/s out (one channel)
MAX_SAMPLES = 1_000_000   # per row; longer pixel times get a lower rate
TIMEOUT_PAD_S = 5.0


def row_timing(n_pixels, time_per_pixel, target_hz=TARGET_RATE_HZ, max_hz=MAX_RATE_HZ,
               max_samples=MAX_SAMPLES):
    """(samples per pixel, sample rate in Hz) for a row. The rate is set so a
    pixel lasts exactly time_per_pixel."""
    n = max(1, int(n_pixels))
    tpp = float(time_per_pixel)
    if tpp <= 0:
        raise ValueError("time per pixel must be > 0")
    per = max(1, int(round(tpp * target_hz)))
    per = max(1, min(per, max_samples // n))
    while per / tpp > max_hz and per > 1:
        per -= 1
    rate = per / tpp
    if rate > max_hz:
        raise ValueError(f"{1e6 * tpp:.1f} µs per pixel is too short for the DAQ (max {max_hz:g} samples/s).")
    return per, rate


def pixel_means(samples, n_pixels, per, settle_fraction=0.0):
    """Mean of each pixel's block of per samples, skipping its first
    settle_fraction (always keeping at least one sample)."""
    data = np.asarray(samples, dtype=float)[: n_pixels * per].reshape(n_pixels, per)
    skip = min(per - 1, int(per * max(0.0, float(settle_fraction))))
    return data[:, skip:].mean(axis=1)


def photodiode_row(positioner, positions, time_per_pixel, device, channel, settle_fraction=0.0,
                   ai_range=(-10.0, 10.0), nidaqmx_module=None):
    """Step positioner (a NidaqPositionController) through positions in one
    hardware-timed row and return the photodiode's mean volts per pixel.
    Leaves the axis at the last position (and the positioner knowing it).
    Call on the DAQ worker."""
    if nidaqmx_module is None:
        import nidaqmx as nidaqmx_module  # here, so the window opens without NI-DAQmx
    from nidaqmx.constants import AcquisitionType

    positions = np.asarray(positions, dtype=float)
    n = len(positions)
    per, rate = row_timing(n, time_per_pixel)
    volts = np.array([positioner._microns_to_volts(float(p)) for p in positions])
    for v in (volts.min(), volts.max()):
        positioner.validate_value(float(v))
    # A held AO task (the counter rows keep one open) would claim the channel.
    if hasattr(positioner, "release"):
        positioner.release()
    ao_wave = np.repeat(volts, per)
    total = n * per
    ao_chan = f"{positioner.device_name}/{positioner.write_channel}"
    clock = f"/{device}/ao/SampleClock"
    with nidaqmx_module.Task() as ao, nidaqmx_module.Task() as ai:
        ao.ao_channels.add_ao_voltage_chan(ao_chan)
        ao.timing.cfg_samp_clk_timing(rate=rate, sample_mode=AcquisitionType.FINITE, samps_per_chan=total)
        ai.ai_channels.add_ai_voltage_chan(f"{device}/{channel}", min_val=ai_range[0], max_val=ai_range[1])
        # The input samples on the output's clock: sample i is taken as
        # voltage i is written, so pixels line up exactly.
        ai.timing.cfg_samp_clk_timing(rate=rate, source=clock, sample_mode=AcquisitionType.FINITE,
                                      samps_per_chan=total)
        ao.write(ao_wave.tolist(), auto_start=False)
        ai.start()  # waits for the output's clock
        ao.start()
        data = ai.read(number_of_samples_per_channel=total, timeout=total / rate + TIMEOUT_PAD_S)
        ao.wait_until_done(timeout=TIMEOUT_PAD_S)
    # The output keeps its last value after the task closes.
    positioner.last_write_value = float(volts[-1])
    positioner._last_position_microns = float(positions[-1])
    return pixel_means(data, n, per, settle_fraction)
