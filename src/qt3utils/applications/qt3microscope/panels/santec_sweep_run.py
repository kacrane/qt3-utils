"""
The Santec sweep measurement, apart from its tab (santec_sweep.py).

Sweep holds one press of Start (settings and recorded passes) and writes
its CSV. SweepRun drives the lasers, the DAQ analog inputs (AIStream) and,
for Step sweeps, the SNSPD, on the Santec panel's worker thread, and sends
progress to the tab through a queue. Nothing here touches Tk.
"""

import csv
import json
import logging
import threading
import time
from datetime import datetime

import numpy as np

logger = logging.getLogger("qt3utils.applications.qt3microscope.panels.santec_sweep")  # same Log name as before

SNSPD = "SNSPD"


# ----------------------------------------------------------------------------
# Data
# ----------------------------------------------------------------------------
class Sweep:
    """One press of Start: its settings and the passes recorded so far."""

    def __init__(self, number, settings, channels, units):
        self.number = number
        self.started = datetime.now()
        self.settings = dict(settings)
        self.channels = list(channels)  # recorded, in column order
        self.units = dict(units)        # channel -> "V" or "counts/s"
        self.passes = []                # {"scan", "direction", "wl", "t", "data": {ch: array}}
        self.finished = False
        self.stopped = False
        self.saved_path = None

    def label(self):
        s = self.settings
        kind = "Step" if s["mode"] == "step" else "Continuous"
        two = " two-way" if s.get("two_way") else ""
        n = len({p["scan"] for p in self.passes})
        state = "" if self.finished else " (running)"
        if self.finished and self.stopped:
            state = " (stopped)"
        return (f"{self.number:03d}  {self.started:%H:%M}  {kind}{two} {s['start']:g}–{s['end']:g} nm  "
                f"{n}/{s['scans']} scans{state}")

    def file_stem(self):
        return f"santec_sweep_{self.started:%Y%m%d_%H%M%S}"

    def write_csv(self, path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            f.write("# QT3 Microscope Santec sweep " + json.dumps(
                {"started": self.started.isoformat(timespec="seconds"), "settings": self.settings,
                 "units": self.units}) + "\n")
            w = csv.writer(f)
            w.writerow(["scan", "direction", "wavelength_nm", "time_s"]
                       + [f"{c}_{self.units[c].replace('/', '_per_')}" for c in self.channels])
            for p in self.passes:
                cols = [p["data"][c] for c in self.channels]
                for i in range(len(p["wl"])):
                    w.writerow([p["scan"], p["direction"], f"{p['wl'][i]:.4f}", f"{p['t'][i]:.4f}"]
                               + [f"{col[i]:.6g}" for col in cols])


# ----------------------------------------------------------------------------
# DAQ: one continuous analog-input task for the whole sweep
# ----------------------------------------------------------------------------
class AIStream:
    """Hardware-timed analog input on several channels, read in chunks.
    Sample i was taken at t0 + i / rate (perf_counter seconds)."""

    def __init__(self, device, channels, rate_hz, v_range=(-10.0, 10.0)):
        self.device, self.channels, self.rate = device, list(channels), float(rate_hz)
        self.v_range = v_range
        self.task = None
        self.t0 = None
        self.n = 0

    def start(self):
        import nidaqmx
        from nidaqmx.constants import AcquisitionType
        task = nidaqmx.Task()
        try:
            for ch in self.channels:
                task.ai_channels.add_ai_voltage_chan(f"{self.device}/{ch}",
                                                     min_val=self.v_range[0], max_val=self.v_range[1])
            task.timing.cfg_samp_clk_timing(rate=self.rate, sample_mode=AcquisitionType.CONTINUOUS,
                                            samps_per_chan=int(max(10000, self.rate * 30)))
            task.start()
        except Exception:
            task.close()
            raise
        self.task = task
        self.t0 = time.perf_counter()
        self.n = 0

    def read(self):
        """Everything taken since the last read: (times, array of shape (channels, n))."""
        from nidaqmx.constants import READ_ALL_AVAILABLE
        data = self.task.read(number_of_samples_per_channel=READ_ALL_AVAILABLE, timeout=0)
        arr = np.asarray(data, dtype=float)
        if arr.ndim == 1:
            arr = arr.reshape(len(self.channels), -1) if len(self.channels) > 1 else arr.reshape(1, -1)
        k = arr.shape[1]
        times = self.t0 + (self.n + np.arange(k)) / self.rate
        self.n += k
        return times, arr

    def stop(self):
        if self.task is not None:
            try:
                self.task.stop()
            finally:
                self.task.close()
                self.task = None


class SweepStopped(Exception):
    pass


# ----------------------------------------------------------------------------
# The sweep itself (runs on the Santec worker thread)
# ----------------------------------------------------------------------------
class SweepRun:
    def __init__(self, sweep, ctrl, detectors, device, rate_hz, counter_cfg, events, on_reading):
        self.sweep = sweep
        self.s = sweep.settings
        self.ctrl = ctrl
        self.detectors = [d for d in detectors if d["name"] in sweep.channels]
        self.device = device
        self.rate = float(rate_hz)
        self.counter_cfg = counter_cfg
        self.events = events          # queue to the Tk thread
        self.on_reading = on_reading  # fn(laser_name, wavelength_nm) for the Santec panel
        self.stop_flag = threading.Event()
        self.ai = None
        self.counter = None
        self.count_period = None
        self.laser = None  # the laser used for a Continuous sweep
        self.live_s = 1.0  # seconds between plot updates while a pass runs

    # -- helpers -------------------------------------------------------------
    def check(self):
        if self.stop_flag.is_set():
            raise SweepStopped()

    def sleep_until(self, t):
        while True:
            self.check()
            left = t - time.perf_counter()
            if left <= 0:
                return
            time.sleep(min(left, 0.05))

    def passes(self):
        s = self.s
        up = (s["start"], s["end"], s["speed"], s["points"], "up")
        if not s.get("two_way"):
            return [up]
        down = (s["end"], s["start"], s.get("return_speed") or s["speed"],
                s.get("return_points") or s["points"], "down")
        return [up, down]

    def fixed_laser(self):
        name = self.s.get("laser") or "Auto"
        if name == "Auto":
            return None
        laser = self.ctrl.laser_by_name(name)
        if laser is None:
            raise RuntimeError(f"{name} is not connected.")
        return laser

    def route(self, laser):
        if self.ctrl.active_laser is not laser:
            if self.ctrl.active_laser is not None:
                self.ctrl._write_output(self.ctrl.active_laser, False)
            self.ctrl.route_switch(laser)

    LASER_ON_SETTLE_S = 1.0  # after a laser's output comes on (or a laser switch)

    def set_wavelength(self, wl, laser=None):
        """Set wl; if that turned a laser's output on or switched lasers, wait
        LASER_ON_SETTLE_S so the first reading isn't taken in the dark (the
        2026-12-14 TQLM sweep's first point read PDA50B2 at 9 mV)."""
        before = self.ctrl.active_laser
        was_on = bool(before and before.get("lasing"))
        if laser is None:
            self.ctrl.set_wavelength(wl)  # qt3santec's choice of laser
        else:
            self.route(laser)
            laser["obj"].write(f":WAV {wl}")
            self.ctrl._ensure_output_on(laser)
        if self.ctrl.active_laser is not before or not was_on:
            self.sleep_until(time.perf_counter() + self.LASER_ON_SETTLE_S)
            return True
        return False

    def post(self, kind, **kw):
        self.events.put((kind, kw))

    # -- run -----------------------------------------------------------------
    def run(self):
        s = self.s
        try:
            from qt3utils.applications.qt3_daq_busy_marker import (clear_santec_daq_busy,
                                                                   mark_santec_daq_busy)
        except Exception:  # pragma: no cover
            mark_santec_daq_busy = clear_santec_daq_busy = lambda: None
        mark_santec_daq_busy()
        try:
            time.sleep(0.3)  # a Power at objective burst already under way finishes
            if self.detectors:
                self.ai = AIStream(self.device, [d["channel"] for d in self.detectors], self.rate)
                self.ai.start()
            if SNSPD in self.sweep.channels:
                self.start_counter()
            plan = self.passes()
            if s["mode"] == "step":
                # Go to the start first (output on, laser settled), as qt3santec did.
                self.set_wavelength(float(s["start"]), self.fixed_laser())
                self.sleep_until(time.perf_counter() + 0.5)
            total = s["scans"] * sum(abs(b - a) / sp for a, b, sp, _, _ in plan) \
                + max(0, s["scans"] - 1) * s.get("delay", 0.0)
            self.post("plan", total=total)
            for scan in range(1, s["scans"] + 1):
                for a, b, speed, points, direction in plan:
                    self.check()
                    self.post("pass", scan=scan, direction=direction)
                    if s["mode"] == "step":
                        p = self.step_pass(scan, direction, a, b, speed, points)
                    else:
                        p = self.continuous_pass(scan, direction, a, b, speed, points)
                    self.post("passdone", data=p)
                if scan < s["scans"] and s.get("delay", 0) > 0:
                    self.post("delay", seconds=s["delay"])
                    self.sleep_until(time.perf_counter() + s["delay"])
            return "done"
        except SweepStopped:
            return "stopped"
        finally:
            if s["mode"] == "continuous" and self.laser is not None:
                try:
                    self.ctrl.stop_continuous_sweep(self.laser)
                except Exception:
                    pass
            if self.ai is not None:
                try:
                    self.ai.stop()
                except Exception as e:
                    logger.warning("DAQ stop failed: %r", e)
            if self.counter is not None:
                try:
                    self.counter.stop()
                except Exception as e:
                    logger.warning("SNSPD counter stop failed: %r", e)
            clear_santec_daq_busy()

    # -- SNSPD -----------------------------------------------------------------
    def start_counter(self):
        from qt3utils.applications.qt3microscope.counters import make_counter
        a, b, speed, points, _ = self.passes()[0]
        dwell = abs(b - a) / speed / points
        # Each point reads two counter periods: the first can have started
        # before the wavelength moved, so it is thrown away.
        self.count_period = max(0.001, round(dwell / 2, 3))
        self.counter = make_counter(self.counter_cfg, self.count_period)
        self.counter.start()
        time.sleep(0.1)
        for _ in range(3):
            self.counter.sample_batch_counts()

    def read_counts(self):
        c = self.counter
        try:
            c.drain_buffered_counts()
        except Exception:
            pass
        c.sample_batch_counts()  # partly before the move
        return float(c.sample_batch_counts()) / self.count_period

    # -- Step -----------------------------------------------------------------
    def step_pass(self, scan, direction, a, b, speed, points):
        s = self.s
        points = max(2, int(points))
        wls = np.linspace(a, b, points)
        dwell = abs(b - a) / speed / points
        settle = max(0.0, s.get("settle_ms", 0.0)) / 1000.0
        laser = self.fixed_laser()
        names = self.sweep.channels
        out = {"scan": scan, "direction": direction, "wl": [], "t": [], "data": {n: [] for n in names}}
        t_start = time.perf_counter()
        sweep_t0 = self.sweep_t0 = getattr(self, "sweep_t0", t_start)
        last_post = 0.0
        for k, wl in enumerate(wls):
            self.check()
            if self.set_wavelength(float(wl), laser):
                t_start = time.perf_counter() - k * dwell  # waited for the laser: keep the full dwell
            if settle:
                time.sleep(settle)
            t_from = time.perf_counter()
            if self.ai is not None:
                self.ai.read()  # drop samples taken while moving
            values = {}
            if self.counter is not None:
                values[SNSPD] = self.read_counts()
            # Average the photodiodes until this point's time is up (at least 2 samples).
            self.sleep_until(max(t_start + (k + 1) * dwell, time.perf_counter() + 2.0 / self.rate))
            if self.ai is not None:
                times, arr = self.ai.read()
                keep = times >= t_from
                if not np.any(keep):
                    keep = np.ones(arr.shape[1], dtype=bool)
                for d, row in zip(self.detectors, arr):
                    values[d["name"]] = float(np.mean(row[keep])) if row.size else float("nan")
            out["wl"].append(float(wl))
            out["t"].append(time.perf_counter() - sweep_t0)
            for n in names:
                out["data"][n].append(values.get(n, float("nan")))
            now = time.perf_counter()
            if now - last_post > self.live_s:
                last_post = now
                self.post("points", data=_arrays(out), fraction=(k + 1) / points)
                active = self.ctrl.active_laser
                self.on_reading(active["name"] if active else None, float(wl))
        return _arrays(out)

    # -- Continuous -----------------------------------------------------------
    def continuous_pass(self, scan, direction, a, b, speed, points):
        ctrl = self.ctrl
        laser = self.fixed_laser() or ctrl.check_continuous_range(min(a, b), max(a, b))
        if laser is None:
            raise RuntimeError(f"No single laser covers {a:g}–{b:g} nm.")
        self.laser = laser
        duration = abs(b - a) / speed
        ctrl.stop_continuous_sweep(laser)
        time.sleep(0.2)
        was_on = ctrl.active_laser is laser and bool(laser.get("lasing"))
        ctrl.configure_continuous_sweep(laser, a, b, int(speed), 1)  # one-way; returns are their own pass
        if not was_on:  # output just came on (or the laser switched): let it settle
            self.sleep_until(time.perf_counter() + self.LASER_ON_SETTLE_S)
        self.on_reading(laser["name"], a)
        names = [d["name"] for d in self.detectors]
        n_bins = max(2, int(points))
        edges = np.linspace(0.0, 1.0, n_bins + 1)
        mids = (edges[:-1] + edges[1:]) / 2
        wl_bins = a + mids * (b - a)
        times_all, data_all = [], []
        # Running bin sums at the set speed, so the plot can follow the sweep.
        acc = {"sums": np.zeros((len(names), n_bins)), "counts": np.zeros(n_bins), "done": 0}

        def bin_into(t, arr, t_run, span, sums, counts):
            frac = (t - t_run) / span
            keep = (frac >= 0) & (frac < 1)
            if not np.any(keep):
                return
            idx = np.minimum((frac[keep] * n_bins).astype(int), n_bins - 1)
            counts += np.bincount(idx, minlength=n_bins)
            for i, row in enumerate(arr):
                sums[i] += np.bincount(idx, weights=row[keep], minlength=n_bins)

        def take():
            if self.ai is not None:
                t, arr = self.ai.read()
                if t.size:
                    times_all.append(t)
                    data_all.append(arr)

        def catch_up(t_run):
            while acc["done"] < len(times_all):
                k = acc["done"]
                bin_into(times_all[k], data_all[k], t_run, duration, acc["sums"], acc["counts"])
                acc["done"] += 1

        def result(sums, counts, upto=n_bins):
            out = {"scan": scan, "direction": direction, "wl": wl_bins[:upto],
                   "t": (t_run - sweep_t0 + mids * duration)[:upto], "data": {}}
            with np.errstate(invalid="ignore", divide="ignore"):
                for i, n in enumerate(names):
                    out["data"][n] = np.where(counts > 0, sums[i] / np.maximum(counts, 1), np.nan)[:upto]
            for n in self.sweep.channels:
                out["data"].setdefault(n, np.full(upto, np.nan))
            return out

        # Wait for the laser to reach the start and stand by.
        t_end = time.perf_counter() + 30
        while ctrl.get_sweep_status(laser) not in (0, 3):
            self.check()
            if time.perf_counter() > t_end:
                raise RuntimeError(f"{laser['name']} did not get ready to sweep.")
            time.sleep(0.05)
        take()
        times_all.clear()
        data_all.clear()
        ctrl.start_continuous_sweep(laser)
        t_cmd = time.perf_counter()
        t_run = t_stop = None
        sweep_t0 = self.sweep_t0 = getattr(self, "sweep_t0", t_cmd)
        last_post = 0.0
        deadline = t_cmd + 2 * duration + 15
        while True:
            if self.stop_flag.is_set():
                ctrl.stop_continuous_sweep(laser)
                raise SweepStopped()
            q0 = time.perf_counter()
            status = ctrl.get_sweep_status(laser)
            q = (q0 + time.perf_counter()) / 2
            if status == 1 and t_run is None:
                t_run = q
            elif t_run is not None and status in (0, 3):
                t_stop = q
                break
            if q > deadline:
                raise RuntimeError(f"{laser['name']}'s sweep did not finish.")
            take()
            now = time.perf_counter()
            if t_run is not None and now - last_post > self.live_s:
                last_post = now
                catch_up(t_run)
                frac = min(1.0, (now - t_run) / duration)
                upto = max(1, min(n_bins, int(frac * n_bins)))
                self.post("points", data=result(acc["sums"], acc["counts"], upto), fraction=frac)
                self.on_reading(laser["name"], a + frac * (b - a))
            time.sleep(0.005)
        time.sleep(0.05)
        take()
        if t_run is None:
            raise RuntimeError(f"{laser['name']} never reported its sweep running.")
        # Wavelength from the time since the sweep started, at the set speed.
        # (The status polls are a few ms apart and the laser's speed is exact,
        # so the measured end is used only if it is far off.)
        span = t_stop - t_run
        if abs(span - duration) > max(0.1, 0.05 * duration):
            logger.warning("Santec sweep took %.3f s, expected %.3f s; using the measured time", span, duration)
            sums, counts = np.zeros((len(names), n_bins)), np.zeros(n_bins)
            for t, arr in zip(times_all, data_all):
                bin_into(t, arr, t_run, span, sums, counts)
            out = result(sums, counts)
            out["t"] = t_run - sweep_t0 + mids * span
        else:
            catch_up(t_run)
            out = result(acc["sums"], acc["counts"])
        self.on_reading(laser["name"], b)
        return out


def _arrays(p):
    return {"scan": p["scan"], "direction": p["direction"], "wl": np.asarray(p["wl"], float),
            "t": np.asarray(p["t"], float), "data": {k: np.asarray(v, float) for k, v in p["data"].items()}}
