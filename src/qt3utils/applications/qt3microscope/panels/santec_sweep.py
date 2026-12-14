"""
Santec sweep tab: wavelength sweeps of the TQLM's Santec TSL lasers, with the
photodiodes on the DAQ (and, for Step sweeps, the SNSPD counts) recorded at
each wavelength.

A simpler version of the standalone qt3santec app's Sweeps section
(Kendall, 2026-12-14):

- One form for both sweep types. Step sets each wavelength in turn and
  averages the detectors over the time spent there. Continuous uses the
  laser's own sweep (:WAV:SWE) and gives each DAQ sample a wavelength from
  its time since the sweep started, then averages them into Points bins.
- Start, End, Speed (nm/s), Points per pass and Scans. "Two-way" adds a
  pass back down after each pass up. The return speed and points, the delay
  between scans, the laser choice, the settle time per step and the DAQ rate
  are behind "More settings".
  (qt3santec's separate up/down time, pixels and subpixels boxes became
  Speed and Points: subpixels only multiplied the number of steps.)
- Each Start makes a new sweep in the Sweep list (the newest is shown), and
  each sweep is saved as a CSV by itself. Save sweep writes a CSV and a PNG
  where you choose.
- Lines (latest scan bold, earlier ones faint, return passes dashed) or Map
  (scan against wavelength). Show picks "Col: <detector>" (photodiode or
  SNSPD), "Exc: <detector>" (laser power) or "Col / Exc", their ratio. The plot toolbar's zoom and ⌂ replace qt3santec's min/max boxes.

The sweep runs on the Santec panel's worker, so nothing else talks to the
lasers meanwhile, and it marks the DAQ busy (qt3_daq_busy_marker), so the
Power at objective readings pause. With the SNSPD recorded, the scope lets
go of the counter and the scan tabs and piezos wait, as during an image scan.

Profile (hardware: santec_sweep:): device, detectors [{name, channel,
label, reference}], daq_rate_hz, save_dirs. The SNSPD is the scope's counter.
"""

import csv
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, ttk

import numpy as np

from qt3utils.applications.qt3microscope import savedir
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import StatusLine, ToolTip

logger = logging.getLogger(__name__)

STATE_PATH = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope_santec_sweep.json")
SAVE_DIRS = [r"M:\qt3microscope_santec", r"\\host-m.coral.uw.edu\mhome\qt3microscope_santec"]
CONT_SPEEDS = [1, 2, 5, 10, 20, 50, 100, 200]  # nm/s the TSL's own sweep accepts
SNSPD = "SNSPD"
RATIO = "Col / Exc"  # the Show choice: collection divided by excitation
MAX_SWEEPS = 30  # kept in the Sweep list


def _mmss(seconds):
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(values):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(values, f, indent=1)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        logger.warning("could not save Santec sweep settings: %r", e)


def _reachable(path):
    parent = os.path.dirname(os.path.normpath(path))
    try:
        return os.path.isdir(path) or (bool(parent) and os.path.isdir(parent))
    except OSError:
        return False


def auto_save_dir(candidates):
    for d in candidates:
        if _reachable(d):
            return d
    return os.path.join(os.path.expanduser("~"), "Documents", "qt3microscope_santec")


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


# ----------------------------------------------------------------------------
# The tab
# ----------------------------------------------------------------------------
class SantecSweepTab:
    def __init__(self, parent, hub, cfg, santec=None, scope_cfg=None, engine=None, scale=1.0):
        self.hub = hub
        self.cfg = cfg or {}
        self.santec = santec          # the Santec drawer panel
        self.scope_cfg = scope_cfg    # the SNSPD (scope's counter)
        self.engine = engine          # ScanEngine: takes the counter from the scope
        self.scale = scale
        self.worker = hub.worker("santec")
        self.device = self.cfg.get("device", "Dev1")
        self.detectors = [dict(d) for d in (self.cfg.get("detectors") or [])]
        self.reference = next((d["name"] for d in self.detectors if d.get("reference")), None)
        self.rate = float(self.cfg.get("daq_rate_hz", 10000))
        self.save_dirs = self.cfg.get("save_dirs") or SAVE_DIRS
        self.sweeps = []
        self.shown = None
        self.run = None
        self.events = queue.Queue()
        self._closing = False
        self._dirty = False
        self._live = None
        self._live_artist = None
        self._last_full = 0.0
        self._using_counter = False
        self._expected = 0.0
        self._progress = (0, 0.0)
        self._t_started = 0.0
        self.saved = _load_state()
        self.msg = StatusLine(hub, "Santec sweep")
        self.frame = ttk.Frame(parent)
        self.frame.pack(fill="both", expand=True)
        self._build()
        self._load_settings()
        self._update_hint()
        self._update_buttons()
        hub.on_close(self.close)
        self.frame.after(200, self._pump)

    def px(self, v):
        return int(round(v * self.scale))

    # -- GUI -----------------------------------------------------------------
    def _build(self):
        left = ttk.Frame(self.frame, padding=(8, 8))
        left.pack(side="left", fill="y")
        self.left = left
        bold = ("TkDefaultFont", 11, "bold")
        r = 0
        ttk.Label(left, text="Sweep", font=bold).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        ttk.Label(left, text="Type").grid(row=r, column=0, sticky="w", pady=2)
        self.mode = tk.StringVar(value="step")
        seg = ttk.Frame(left)
        seg.grid(row=r, column=1, sticky="w", padx=(6, 0))
        for val, text in (("step", "Step"), ("continuous", "Continuous")):
            ttk.Radiobutton(seg, text=text, value=val, variable=self.mode,
                            command=self._mode_changed).pack(side="left", padx=(0, 6))
        ToolTip(seg, "Step: sets each wavelength in turn and averages the detectors while it is there "
                "(SNSPD counts possible). Continuous: the laser sweeps by itself at one of its set "
                "speeds and the DAQ samples are averaged into Points bins (faster, photodiodes only).")
        r += 1
        self.e_start = self._entry(r, "Start (nm)", 12)
        r += 1
        self.e_end = self._entry(r, "End (nm)", 12)
        r += 1
        ttk.Label(left, text="Speed (nm/s)").grid(row=r, column=0, sticky="w", pady=2)
        self.e_speed = ttk.Combobox(left, width=10, values=[str(v) for v in CONT_SPEEDS])
        self.e_speed.grid(row=r, column=1, sticky="w", padx=(6, 0), pady=2)
        ToolTip(self.e_speed, "Step: any speed (sets the time per point). Continuous: one of the "
                "laser's sweep speeds, " + ", ".join(map(str, CONT_SPEEDS)) + " nm/s.")
        r += 1
        self.e_points = self._entry(r, "Points", 12)
        ToolTip(self.e_points, "Wavelengths per pass, including both ends (Continuous: bins the DAQ "
                "samples are averaged into).")
        r += 1
        self.hint = ttk.Label(left, text="", foreground=C.muted)
        self.hint.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.e_scans = self._entry(r, "Scans", 12)
        r += 1
        self.two_way = tk.BooleanVar(value=False)
        ttk.Checkbutton(left, text="Two-way (sweep back down too)", variable=self.two_way,
                        command=self._update_hint).grid(row=r, column=0, columnspan=2, sticky="w", pady=(4, 2))
        r += 1

        ttk.Label(left, text="Record", font=bold).grid(row=r, column=0, columnspan=2, sticky="w", pady=(10, 0))
        r += 1
        # "Detector": the photodiode behind the flip mirrors or the SNSPD, which
        # share a path, so one or the other (Kendall, 2026-12-14). Other
        # photodiodes (the laser-power one) are plain checkboxes below.
        self.det_on = tk.BooleanVar(value=True)
        self.det_choice = tk.StringVar(value="")
        self.det_radios = {}
        self.extra = {}  # other photodiodes: name -> BooleanVar
        # DAQ channels are in the tooltips (Kendall, 2026-12-14).
        choices = [(d["name"], f"Photodiode {d['name']}") for d in self.detectors if d.get("path")]
        chan = {d["name"]: d["channel"] for d in self.detectors}
        if self.scope_cfg:
            choices.append((SNSPD, "SNSPD counts (Step only)"))
        if choices:
            cb = ttk.Checkbutton(left, text="Collection", variable=self.det_on, command=self._det_changed)
            cb.grid(row=r, column=0, columnspan=2, sticky="w")
            ToolTip(cb, "The photodiode behind the flip mirrors or the SNSPD (same light path, so one "
                    "at a time). With automatic mirrors on (File > Preferences), Start sweep moves the "
                    "mirrors to the one picked.")
            r += 1
            self.det_choice.set(choices[0][0])
            for name, text in choices:
                rb = ttk.Radiobutton(left, text=text, value=name, variable=self.det_choice)
                rb.grid(row=r, column=0, columnspan=2, sticky="w", padx=(self.px(22), 0))
                self.det_radios[name] = rb
                r += 1
                if name in chan:
                    ToolTip(rb, f"{name} on DAQ {self.device}/{chan[name]}, behind the flip mirrors.")
            if SNSPD in self.det_radios:
                ToolTip(self.det_radios[SNSPD], "Counts per second at each wavelength (PLE-style). The "
                        "scope pauses and the piezos and scans wait while the sweep runs. Each point "
                        "reads two counter periods of half the time per point and keeps the second.")
        for d in self.detectors:
            if d.get("path"):
                continue
            var = tk.BooleanVar(value=True)
            text = f"Excitation: {d['name']}" if d.get("reference") else (d.get("label") or d["name"])
            cb = ttk.Checkbutton(left, text=text, variable=var)
            cb.grid(row=r, column=0, columnspan=2, sticky="w")
            if d.get("reference"):
                ToolTip(cb, f"{d['name']} on DAQ {self.device}/{d['channel']}: the laser power "
                        "(excitation) from the beam sampler.")
            else:
                ToolTip(cb, f"{d['name']} on DAQ {self.device}/{d['channel']}.")
            self.extra[d["name"]] = var
            r += 1

        self.more_btn = ttk.Button(left, text="⚙ More settings", command=self._toggle_more)
        self.more_btn.grid(row=r, column=0, columnspan=2, sticky="w", pady=(10, 2))
        r += 1
        more = ttk.Frame(left)
        more.grid(row=r, column=0, columnspan=2, sticky="we")
        more.grid_remove()
        self.more = more
        r += 1
        self.e_delay = self._entry(0, "Delay between scans (s)", 8, master=more)
        self.e_rspeed = self._entry(1, "Return speed (nm/s)", 8, master=more)
        self.e_rpoints = self._entry(2, "Return points", 8, master=more)
        ToolTip(self.e_rspeed, "Two-way only. Blank: same as the way up.")
        ToolTip(self.e_rpoints, "Two-way only. Blank: same as the way up.")
        ttk.Label(more, text="Laser").grid(row=3, column=0, sticky="w", pady=2)
        self.laser_choice = ttk.Combobox(more, width=8, state="readonly", values=["Auto"])
        self.laser_choice.grid(row=3, column=1, sticky="w", padx=(6, 0), pady=2)
        self.laser_choice.set("Auto")
        self.laser_choice.bind("<Button-1>", lambda e: self._fill_lasers(), add="+")
        ToolTip(self.laser_choice, "Auto: Step picks the best laser for each wavelength (as qt3santec); "
                "Continuous uses the first laser that covers the whole range.")
        self.e_settle = self._entry(4, "Settle per step (ms)", 8, master=more)
        ToolTip(self.e_settle, "Step only: wait after each wavelength change before averaging.")
        self.e_rate = self._entry(5, "DAQ rate (Hz)", 8, master=more)
        for e in (self.e_start, self.e_end, self.e_points, self.e_scans, self.e_rspeed, self.e_rpoints,
                  self.e_delay):
            e.bind("<KeyRelease>", lambda ev: self._update_hint(), add="+")
        self.e_speed.bind("<KeyRelease>", lambda ev: self._update_hint(), add="+")
        self.e_speed.bind("<<ComboboxSelected>>", lambda ev: self._update_hint(), add="+")

        # Autosave (Kendall, 2026-12-14): on by default, folder shown and
        # changeable; each sweep is written as a CSV when it ends.
        save = ttk.Frame(left)
        save.grid(row=r, column=0, columnspan=2, sticky="we", pady=(10, 0))
        save.columnconfigure(1, weight=1)
        self.autosave = tk.BooleanVar(value=True)
        ttk.Checkbutton(save, text="Autosave", variable=self.autosave,
                        command=self._show_save_dir).grid(row=0, column=0, sticky="w")
        ttk.Button(save, text="Folder...", command=self._pick_save_dir).grid(row=0, column=2, sticky="e")
        self.save_dir_lbl = ttk.Label(save, text="", foreground=C.muted)
        self.save_dir_lbl.grid(row=1, column=0, columnspan=3, sticky="w")
        ToolTip(self.save_dir_lbl, lambda: "Each sweep is written as a CSV here when it ends (also when "
                "stopped): " + (self.save_dir or auto_save_dir(self.save_dirs)))
        r += 1
        self.save_dir = None

        self.go_btn = tk.Button(left, text="Start sweep", bg=C.go, fg="white", activebackground=C.go,
                                activeforeground="white", font=("TkDefaultFont", 11, "bold"),
                                command=self._go_or_stop)
        self.go_btn.grid(row=r, column=0, columnspan=2, sticky="we", pady=(12, 4))
        r += 1
        self.bar = ttk.Progressbar(left, orient="horizontal", mode="determinate", maximum=1000)
        self.bar.grid(row=r, column=0, columnspan=2, sticky="we")
        r += 1
        self.prog_text = ttk.Label(left, text="", foreground=C.muted)
        self.prog_text.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.laser_text = ttk.Label(left, text="", foreground=C.muted, wraplength=self.px(240))
        self.laser_text.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.saved_text = ttk.Label(left, text="", foreground=C.muted)
        self.saved_text.grid(row=r, column=0, columnspan=2, sticky="w")
        self._saved_path = ""
        ToolTip(self.saved_text, lambda: self._saved_path or "No file yet")

        # Right: sweep list, what to show, plot.
        right = ttk.Frame(self.frame)
        right.pack(side="left", fill="both", expand=True)
        top = ttk.Frame(right, padding=(4, 6))
        top.pack(fill="x")
        ttk.Label(top, text="Sweep").pack(side="left")
        self.pick = ttk.Combobox(top, state="readonly", width=30)
        self.pick.pack(side="left", padx=6)
        self.pick.bind("<<ComboboxSelected>>", lambda e: self._show(self.sweeps[::-1][self.pick.current()]))
        ttk.Label(top, text="Show").pack(side="left", padx=(8, 0))
        self.show_ch = ttk.Combobox(top, state="readonly", width=12)
        self.show_ch.pack(side="left", padx=4)
        self.show_ch.bind("<<ComboboxSelected>>", lambda e: self._show_picked())
        ToolTip(self.show_ch, "Col: the collection detector (photodiode or SNSPD). Exc: the excitation "
                "photodiode (laser power). Col / Exc: their ratio point by point, which takes out the "
                "laser's power changes with wavelength (the saved data stay raw).")
        self._show_keys = {}
        self._show_kinds = {}
        self.view = tk.StringVar(value="lines")
        for val, text in (("lines", "Lines"), ("map", "Map")):
            ttk.Radiobutton(top, text=text, value=val, variable=self.view,
                            command=self.redraw).pack(side="left", padx=(8 if val == "lines" else 2, 0))
        # Saving is the plot toolbar's disk button (CSV + PNG); every sweep is
        # also saved as a CSV by itself.
        self.save_btn = None
        ToolTip(self.pick, "Sweeps from this session, newest first. The disk button under the plot "
                "saves the shown sweep (CSV and PNG) where you choose.")

        self.plot = ttk.Frame(right)
        self.plot.pack(side="top", fill="both", expand=True)
        self.fig = None
        self.toolbar = None
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
            self.fig = Figure(figsize=(4, 3), dpi=96 * self.scale)
            self.ax = self.fig.add_subplot(111)
            self.cbar = None
            self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot)
            self.canvas.get_tk_widget().configure(width=self.px(300), height=self.px(220))
            on_save = self.save_as

            class _Toolbar(NavigationToolbar2Tk):
                def save_figure(self, *args):
                    on_save()

            tb = _Toolbar(self.canvas, self.plot, pack_toolbar=False)
            self.toolbar = tb
            tb.update()
            tb.pack(side="bottom", fill="x")
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.canvas.get_tk_widget().bind("<Configure>", self._fit, add="+")
        except Exception as e:
            ttk.Label(self.plot, text=f"No plot: {e}", foreground=C.red).pack(anchor="w")
        self.redraw()

    def _entry(self, row, label, width, master=None):
        master = master or self.left
        ttk.Label(master, text=label).grid(row=row, column=0, sticky="w", pady=2)
        e = ttk.Entry(master, width=width)
        e.grid(row=row, column=1, sticky="w", padx=(6, 0), pady=2)
        return e

    def _det_changed(self):
        state = "normal" if self.det_on.get() else "disabled"
        step = self.mode.get() == "step"
        for name, rb in self.det_radios.items():
            rb.configure(state=state if (name != SNSPD or step) else "disabled")

    def _channels(self, mode):
        """What a sweep of this mode records, in column order."""
        out = []
        if self.det_on.get() and self.det_choice.get():
            out.append(self.det_choice.get())
        out += [n for n, v in self.extra.items() if v.get()]
        return out

    def _show_save_dir(self):
        folder = self.save_dir or auto_save_dir(self.save_dirs)
        short = folder if len(folder) <= 34 else "…" + folder[-33:]
        self.save_dir_lbl.configure(text=f"to {short}" if self.autosave.get() else "off: save with 💾 under the plot",
                                    foreground=C.muted)

    def _pick_save_dir(self):
        folder = filedialog.askdirectory(parent=self.frame, title="Autosave Santec sweeps in",
                                         initialdir=self.save_dir or auto_save_dir(self.save_dirs),
                                         mustexist=False)
        if folder:
            self.save_dir = os.path.normpath(folder)
            self.autosave.set(True)
            self._show_save_dir()
            self._save_settings()

    def _toggle_more(self):
        if self.more.winfo_ismapped():
            self.more.grid_remove()
        else:
            self.more.grid()

    def _fit(self, event):
        if self.fig is None or event.width < 20 or event.height < 20:
            return
        self.fig.set_size_inches(event.width / self.fig.dpi, event.height / self.fig.dpi, forward=False)
        try:
            self.fig.tight_layout()
        except Exception:
            pass
        self.canvas.draw_idle()

    def _fill_lasers(self):
        names = ["Auto"]
        ctrl = getattr(self.santec, "ctrl", None) if self.santec else None
        if ctrl is not None:
            names += [f"{l['name']}" for l in ctrl.lasers]
        else:
            names += [l.get("name") for l in ((self.santec.cfg if self.santec else {}).get("lasers") or [])]
        self.laser_choice.configure(values=names)

    # -- settings ------------------------------------------------------------
    ENTRY_KEYS = ("start", "end", "points", "scans", "delay", "return_speed", "return_points",
                  "settle_ms", "rate_hz")

    def _entries(self):
        return {"start": self.e_start, "end": self.e_end, "points": self.e_points, "scans": self.e_scans,
                "delay": self.e_delay, "return_speed": self.e_rspeed, "return_points": self.e_rpoints,
                "settle_ms": self.e_settle, "rate_hz": self.e_rate}

    def _load_settings(self):
        d = self.saved
        defaults = {"start": "1520", "end": "1580", "points": "601", "scans": "1", "delay": "0",
                    "return_speed": "", "return_points": "", "settle_ms": "0",
                    "rate_hz": f"{self.rate:g}"}
        for key, e in self._entries().items():
            e.delete(0, "end")
            e.insert(0, str(d.get(key, defaults[key])))
        self.e_speed.set(str(d.get("speed", "2")))
        self.mode.set(d.get("mode", "step"))
        self.two_way.set(bool(d.get("two_way", False)))
        if d.get("laser"):
            self.laser_choice.set(d["laser"])
        self.det_on.set(bool(d.get("detector_on", True)))
        if d.get("detector") in self.det_radios:
            self.det_choice.set(d["detector"])
        for name, var in self.extra.items():
            if name in (d.get("record") or {}):
                var.set(bool(d["record"][name]))
        self.view.set(d.get("view", "lines"))
        self._show_kind = d.get("show", "col")
        self.autosave.set(bool(d.get("autosave", True)))
        self.save_dir = d.get("save_dir") or None
        self._show_save_dir()
        self._mode_changed()

    def _save_settings(self):
        d = {k: e.get().strip() for k, e in self._entries().items()}
        d.update(speed=self.e_speed.get().strip(), mode=self.mode.get(), two_way=bool(self.two_way.get()),
                 laser=self.laser_choice.get(), detector_on=bool(self.det_on.get()),
                 detector=self.det_choice.get(), record={k: bool(v.get()) for k, v in self.extra.items()},
                 view=self.view.get(), show=getattr(self, "_show_kind", "col"),
                 autosave=bool(self.autosave.get()), save_dir=self.save_dir or "")
        _save_state(d)

    def _mode_changed(self):
        step = self.mode.get() == "step"
        self._det_changed()
        self.e_settle.configure(state="normal" if step else "disabled")
        self._update_hint()

    def _parse(self):
        """The form as numbers, or raise ValueError with a message for the user."""
        def num(e, name, kind=float, blank=None):
            text = e.get().strip()
            if not text:
                if blank is not None:
                    return blank
                raise ValueError(f"Type a value for {name}.")
            try:
                return kind(float(text)) if kind is int else kind(text)
            except ValueError:
                raise ValueError(f"{name} must be a number.")
        s = {"mode": self.mode.get(), "two_way": bool(self.two_way.get())}
        s["start"] = num(self.e_start, "Start")
        s["end"] = num(self.e_end, "End")
        s["speed"] = num(self.e_speed, "Speed")
        s["points"] = num(self.e_points, "Points", int)
        s["scans"] = num(self.e_scans, "Scans", int)
        s["delay"] = num(self.e_delay, "Delay", blank=0.0)
        s["return_speed"] = num(self.e_rspeed, "Return speed", blank=0.0) or None
        s["return_points"] = num(self.e_rpoints, "Return points", int, blank=0) or None
        s["settle_ms"] = num(self.e_settle, "Settle", blank=0.0)
        s["rate_hz"] = num(self.e_rate, "DAQ rate", blank=self.rate)
        s["laser"] = self.laser_choice.get() or "Auto"
        if s["start"] == s["end"]:
            raise ValueError("Start and End must differ.")
        if s["speed"] <= 0 or (s["return_speed"] is not None and s["return_speed"] <= 0):
            raise ValueError("Speed must be larger than 0.")
        if s["points"] < 2 or (s["return_points"] is not None and s["return_points"] < 2):
            raise ValueError("Points must be 2 or more.")
        if s["scans"] < 1:
            raise ValueError("Scans must be 1 or more.")
        if not 10 <= s["rate_hz"] <= 250000:
            raise ValueError("DAQ rate must be 10 to 250000 Hz.")
        if s["mode"] == "continuous":
            for key in ("speed", "return_speed"):
                if s[key] is not None and s[key] not in CONT_SPEEDS:
                    raise ValueError("Continuous sweeps run at " + ", ".join(map(str, CONT_SPEEDS))
                                     + " nm/s (the laser's own speeds).")
        return s

    def _update_hint(self):
        try:
            s = self._parse()
        except ValueError:
            self.hint.configure(text="")
            return
        span = abs(s["end"] - s["start"])
        t_pass = span / s["speed"]
        step = span / (s["points"] - 1)
        total = t_pass
        if s["two_way"]:
            total += span / (s["return_speed"] or s["speed"])
        total = total * s["scans"] + s["delay"] * (s["scans"] - 1)
        per = f"{t_pass / s['points'] * 1000:.0f} ms per point" if s["mode"] == "step" else ""
        text = f"{step:.3g} nm steps · {_mmss(t_pass)} per pass"
        text += f"\n{per + ' · ' if per else ''}about {_mmss(total)} in all"
        self.hint.configure(text=text)

    # -- start / stop ------------------------------------------------------------
    def _update_buttons(self):
        running = self.run is not None
        self.go_btn.configure(text="Stop sweep" if running else "Start sweep",
                              bg=C.stop if running else C.go,
                              activebackground=C.stop if running else C.go)
        if self.save_btn is not None:
            self.save_btn.configure(state="normal" if self.shown is not None else "disabled")

    def _go_or_stop(self):
        if self.run is not None:
            self.run.stop_flag.set()
            self.prog_text.configure(text="Stopping...")
            return
        self.start()

    def start(self):
        try:
            s = self._parse()
        except ValueError as e:
            self.msg.set(str(e), "warning")
            return
        self._save_settings()
        santec = self.santec
        ctrl = getattr(santec, "ctrl", None)
        if santec is None or not santec.connected():
            self.msg.set("Connect the Santec in the drawer first (⚙ in its section).", "warning")
            return
        if getattr(santec, "_busy", False):
            self.msg.set("The Santec drawer is busy; try again in a moment.", "warning")
            return
        channels = self._channels(s["mode"])
        if SNSPD in channels and s["mode"] != "step":
            self.msg.set("The SNSPD works with Step sweeps only: pick Step or the photodiode.", "warning")
            return
        if not channels:
            self.msg.set("Tick something to record under Record.", "warning")
            return
        # Range checks against the connected lasers.
        lo, hi = min(s["start"], s["end"]), max(s["start"], s["end"])
        fixed = None if s["laser"] == "Auto" else ctrl.laser_by_name(s["laser"])
        if s["laser"] != "Auto" and fixed is None:
            self.msg.set(f"{s['laser']} is not connected; pick Auto or another laser.", "warning")
            return
        if fixed is not None and not (fixed["min"] <= lo and hi <= fixed["max"]):
            self.msg.set(f"{fixed['name']} covers {fixed['min']:.0f}–{fixed['max']:.0f} nm only.", "warning")
            return
        if s["mode"] == "continuous" and fixed is None and ctrl.check_continuous_range(lo, hi) is None:
            self.msg.set(f"No single laser covers {lo:g}–{hi:g} nm; Continuous needs one laser. "
                         "Use Step or a smaller range.", "warning")
            return
        if s["mode"] == "step" and fixed is None:
            grid = np.linspace(lo, hi, 200)
            if not all(any(l["min"] <= w <= l["max"] for l in ctrl.lasers) for w in grid):
                self.msg.set(f"The connected lasers don't cover all of {lo:g}–{hi:g} nm.", "warning")
                return
        if SNSPD in channels:
            dwell = abs(s["end"] - s["start"]) / s["speed"] / s["points"]
            if dwell < 0.01:
                self.msg.set("With the SNSPD, each point needs at least 10 ms: lower the speed or the points.",
                             "warning")
                return
        units = {n: ("counts/s" if n == SNSPD else "V") for n in channels}
        self.sweep_settings = s
        self.sweep = Sweep((self.sweeps[-1].number + 1) if self.sweeps else 1, s, channels, units)
        if SNSPD in channels:
            if self.engine is None:
                self.msg.set("The SNSPD needs the scan tabs (scope counter); not available.", "warning")
                return
            if not self.engine.acquire("Santec sweep", self._launch):
                self.msg.set(f"The counter is busy: {self.engine.busy}.", "warning")
                return
            self._using_counter = True
            self.prog_text.configure(text="Waiting for the scope to let go of the counter...")
        else:
            # Mirror-path photodiode: flip the mirrors to it first (only when
            # automatic mirrors are on in File > Preferences; else just go).
            paths = [d["path"] for d in self.detectors if d["name"] in channels and d.get("path")]
            flippers = getattr(self.hub, "flippers", None)
            if paths and flippers is not None and paths[0] in getattr(flippers, "auto_targets", {}):
                self.prog_text.configure(text="Moving the flip mirrors...")
                flippers.auto_switch(paths[0], self._launch, label=f"Auto: {paths[0].capitalize()}")
            else:
                self._launch()

    def _launch(self):
        sweep = self.sweep
        self.sweeps.append(sweep)
        del self.sweeps[:-MAX_SWEEPS]
        self._show(sweep)
        events = self.events
        santec = self.santec

        def on_reading(laser, wl):
            r = dict(santec.reading or {})
            r.update(laser=laser, wavelength_nm=wl, time=time.time(), on=True)
            santec.reading = r  # the chip, header and power panel follow the sweep
            events.put(("laser", {"laser": laser, "wl": wl}))

        counter_cfg = self.scope_cfg
        self.run = SweepRun(sweep, santec.ctrl, self.detectors, self.device, sweep.settings["rate_hz"],
                            counter_cfg, events, on_reading)
        self.run.live_s = max(0.2, float(self.cfg.get("live_plot_s", 1.0)))
        santec.sweeping = True
        santec._update_controls()
        self._t_started = time.time()
        self._progress = (0, 0.0)
        self._passes_total = sweep.settings["scans"] * (2 if sweep.settings["two_way"] else 1)
        self.bar.configure(value=0)
        self.prog_text.configure(text="Starting...")
        self.saved_text.configure(text="")
        self._update_buttons()
        kind = "Step" if sweep.settings["mode"] == "step" else "Continuous"
        self.msg.set(f"{kind} sweep {sweep.settings['start']:g}–{sweep.settings['end']:g} nm started.")
        run = self.run
        self.worker.submit("santec sweep", run.run, self._finished)

    def _finished(self, ok, result):
        sweep = self.sweep
        self.run = None
        sweep.finished = True
        sweep.stopped = (not ok) or result == "stopped"
        santec = self.santec
        santec.sweeping = False
        power = getattr(self.hub, "power", None)
        if power is not None and hasattr(power, "sweep_done"):
            power.sweep_done()
        if self._using_counter and self.engine is not None:
            self._using_counter = False
            self.engine.release()
        if not self._closing:
            santec._update_controls()
            # Read the laser back now that the sweep has let go of it.
            def read_back(r):
                santec.reading = r
                if r and r.get("laser") and r.get("wavelength_nm") is not None and not self._closing:
                    self.laser_text.configure(text=f"{r['laser']} · {r['wavelength_nm']:.3f} nm")
            santec._submit("read", santec._read, read_back, quiet=True)
        self._drain_events()
        path = self._auto_save(sweep)
        where = f" Saved {path}." if path else ""
        if path:
            self.saved_text.configure(text=f"✓ Saved {os.path.basename(path)}", foreground=C.green)
            self._saved_path = path
        elif not self.autosave.get() and sweep.passes:
            self.saved_text.configure(text="Not saved (Autosave off): use 💾 under the plot", foreground=C.orange)
        else:
            self.saved_text.configure(text="Could not save: see the Log" if sweep.passes else "",
                                      foreground=C.red)
        if not ok:
            self.msg.set(f"Sweep failed: {result}.{where}", "warning")
            self.prog_text.configure(text="Failed")
        elif result == "stopped":
            self.msg.set(f"Sweep stopped.{where}")
            self.prog_text.configure(text="Stopped")
        else:
            self.msg.set(f"Sweep done.{where}")
            self.bar.configure(value=1000)
            self.prog_text.configure(text=f"Done in {_mmss(time.time() - self._t_started)}")
        if not self._closing:
            self._refresh_pick()
            self._update_buttons()
            self.redraw()

    def _auto_save(self, sweep):
        if not sweep.passes or not self.autosave.get():
            return None
        folder = self.save_dir or auto_save_dir(self.save_dirs)
        try:
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, sweep.file_stem() + ".csv")
            sweep.write_csv(path)
            sweep.saved_path = path
            return path
        except OSError as e:
            logger.warning("auto-save failed: %r", e)
            self.msg.set(f"Could not save the sweep in {folder}: {e}", "warning")
            return None

    # -- events from the sweep thread ----------------------------------------------
    def _pump(self):
        if self._closing:
            return
        self._drain_events()
        if self._dirty:
            light = self._dirty == "live"
            if light and self._update_live():
                self._dirty = False
            elif light and time.time() - self._last_full < 1.5:
                pass  # Map (or a new line): full redraws at most every 1.5 s while live
            else:
                self._dirty = False
                self.redraw()
        self.frame.after(300, self._pump)

    def _drain_events(self):
        sweep = getattr(self, "sweep", None)
        while True:
            try:
                kind, kw = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "plan":
                self._expected = kw["total"]
            elif kind == "pass":
                self._live = None
                self._live_artist = None
                self._show_progress(0.0)
            elif kind == "points":
                self._live = kw["data"]
                self._feed_power(kw["data"])
                if sweep is self.shown and self._dirty is not True:
                    self._dirty = "live"
                self._show_progress(kw["fraction"])
            elif kind == "progress":
                self._show_progress(kw["fraction"])
            elif kind == "passdone":
                self._live = None
                self._live_artist = None
                self._feed_power(kw["data"])
                sweep.passes.append(kw["data"])
                self._progress = (self._progress[0] + 1, 0.0)
                self._show_progress(0.0, advance=False)
                self._dirty = sweep is self.shown
                self._refresh_pick()
            elif kind == "delay":
                self.prog_text.configure(text=f"Waiting {kw['seconds']:g} s before the next scan")
            elif kind == "laser":
                if kw["laser"]:
                    self.laser_text.configure(text=f"{kw['laser']} · {kw['wl']:.3f} nm")

    def _feed_power(self, p):
        """Give Power at objective the newest excitation reading: its own reads
        pause while the sweep holds the DAQ."""
        power = getattr(self.hub, "power", None)
        y = p["data"].get(self.reference) if self.reference else None
        if power is None or y is None or not len(y) or not hasattr(power, "sweep_reading"):
            return
        good = y[np.isfinite(y)]
        if good.size:
            power.sweep_reading(self.reference, float(np.mean(good[-3:])))

    def _show_progress(self, fraction, advance=True):
        done, _ = self._progress
        if advance:
            self._progress = (done, fraction)
        total = max(1, getattr(self, "_passes_total", 1))
        frac = min(1.0, (done + self._progress[1]) / total)
        self.bar.configure(value=1000 * frac)
        s = self.sweep.settings
        per = 2 if s["two_way"] else 1
        scan = min(s["scans"], done // per + 1)
        elapsed = time.time() - self._t_started
        left = f"{_mmss(elapsed / frac - elapsed)} left" if frac > 0.02 else "estimating time left"
        self.prog_text.configure(text=f"Scan {scan} of {s['scans']} · {left}")

    # -- showing -------------------------------------------------------------------
    def _refresh_pick(self):
        labels = [s.label() for s in self.sweeps[::-1]]
        self.pick.configure(values=labels)
        if self.shown in self.sweeps:
            self.pick.current(self.sweeps[::-1].index(self.shown))

    def _show(self, sweep):
        self.shown = sweep
        self._live = None
        self._fill_show(sweep)
        self._refresh_pick()
        self._update_buttons()
        self.redraw()

    def _fill_show(self, sweep):
        """Show dropdown (Kendall, 2026-12-14): "Col: <detector>", "Exc: <detector>",
        and "Col / Exc" when both were recorded."""
        col = next((n for n in sweep.channels if n == SNSPD or n in self.det_radios), None)
        exc = self.reference if self.reference in sweep.channels else None
        opts = []  # (label, key, kind)
        if col:
            opts.append((f"Col: {col}", col, "col"))
        if exc:
            opts.append((f"Exc: {exc}", exc, "exc"))
        if col and exc:
            opts.append(("Col / Exc", RATIO, "ratio"))
        for n in sweep.channels:
            if n not in (col, exc):
                opts.append((n, n, n))
        self._show_keys = {label: key for label, key, _ in opts}
        self._show_kinds = {label: kind for label, _, kind in opts}
        self.show_ch.configure(values=[o[0] for o in opts], width=max([12] + [len(o[0]) + 2 for o in opts]))
        want = getattr(self, "_show_kind", "col")
        pick = next((o[0] for o in opts if o[2] == want), opts[0][0] if opts else "")
        self.show_ch.set(pick)

    def _show_picked(self):
        self._show_kind = self._show_kinds.get(self.show_ch.get(), "col")
        self.redraw()

    def _key(self):
        return self._show_keys.get(self.show_ch.get())

    def _values(self, p, key):
        if key == RATIO:
            sw = self.shown
            col = next((n for n in sw.channels if n == SNSPD or n in self.det_radios), None)
            y, ref = p["data"].get(col), p["data"].get(self.reference)
            if y is None or ref is None:
                return None
            # Leave out points where the excitation is near zero (laser off or
            # blocked): under 2% of its typical level they would divide by noise.
            good = np.abs(ref[np.isfinite(ref)])
            floor = max(1e-6, 0.02 * float(np.median(good))) if good.size else 1e-6
            with np.errstate(invalid="ignore", divide="ignore"):
                return np.where(np.abs(ref) > floor, y / ref, np.nan)
        return p["data"].get(key)

    def _ylabel(self, key):
        sw = self.shown
        if key == RATIO:
            col = next((n for n in sw.channels if n == SNSPD or n in self.det_radios), "")
            return f"{col} / {self.reference} (Col / Exc)"
        unit = sw.units.get(key, "V") if sw else "V"
        return f"{key} ({unit})"

    def redraw(self):
        if self.fig is None:
            return
        # Keep a zoom made with the toolbar while the same plot is redrawn
        # (new points coming in); a new sweep, channel or view starts unzoomed.
        key = (id(self.shown), self._key(), self.view.get())
        keep = None
        if key == getattr(self, "_drawn_key", None) and self.toolbar is not None \
                and self.toolbar._nav_stack() is not None:
            keep = (self.ax.get_xlim(), self.ax.get_ylim())
        elif self.toolbar is not None:
            self.toolbar._nav_stack.clear()
        self._drawn_key = key
        self._last_full = time.time()
        self.fig.clf()
        self._live_artist = None
        self.ax = self.fig.add_subplot(111)
        ax = self.ax
        ax.set_xlabel("Wavelength (nm)")
        sw = self.shown
        channel = self._key()
        passes = list(sw.passes) if sw else []
        live = getattr(self, "_live", None)
        if live is not None and sw is getattr(self, "sweep", None):
            passes.append(live)
        if not passes or not channel:
            ax.text(0.5, 0.5, "Press Start sweep" if not sw else "Waiting for data...",
                    ha="center", va="center", transform=ax.transAxes, color=C.muted)
            ax.set_yticks([])
        elif self.view.get() == "map":
            self._draw_map(ax, passes, channel)
        else:
            self._draw_lines(ax, passes, channel)
        if keep is not None:
            ax.set_xlim(keep[0])
            ax.set_ylim(keep[1])
        try:
            self.fig.tight_layout()
        except Exception:
            pass
        self.canvas.draw_idle()

    def _update_live(self):
        """New points of the pass under way: move its line instead of
        redrawing the whole figure (keeps the window quick). False if a full
        redraw is needed."""
        line = getattr(self, "_live_artist", None)
        live = getattr(self, "_live", None)
        if line is None or live is None or self.view.get() != "lines" or self.fig is None:
            return False
        key = (id(self.shown), self._key(), self.view.get())
        if key != getattr(self, "_drawn_key", None):
            return False
        y = self._values(live, self._key())
        if y is None:
            return False
        line.set_data(live["wl"], y)
        if self.toolbar is None or self.toolbar._nav_stack() is None:  # not zoomed: follow the data
            self.ax.relim()
            self.ax.autoscale_view(scalex=False)
        self.canvas.draw_idle()
        return True

    def _draw_lines(self, ax, passes, channel):
        last_scan = max(p["scan"] for p in passes)
        faint, strong = "#9db5ea", C.accent
        drew_old = False
        for p in passes:
            y = self._values(p, channel)
            if y is None or not len(y):
                continue
            latest = p["scan"] == last_scan
            style = "--" if p["direction"] == "down" else "-"
            label = None
            if latest and p["direction"] == "up":
                label = f"scan {p['scan']}" + (" (latest)" if last_scan > 1 else "")
            elif latest:
                label = "return"
            elif not drew_old:
                label = f"scans 1–{last_scan - 1}" if last_scan > 2 else "scan 1"
                drew_old = True
            line, = ax.plot(p["wl"], y, style, color=strong if latest else faint,
                            lw=1.4 if latest else 0.9, alpha=1.0 if latest else 0.8, label=label)
            if p is getattr(self, "_live", None):
                self._live_artist = line
        ax.set_ylabel(self._ylabel(channel))
        ax.legend(frameon=False, loc="best", fontsize="small")
        s = self.shown.settings
        ax.set_xlim(min(s["start"], s["end"]), max(s["start"], s["end"]))

    def _draw_map(self, ax, passes, channel):
        s = self.shown.settings
        lo, hi = min(s["start"], s["end"]), max(s["start"], s["end"])
        n_bins = max(2, int(s["points"]))
        scans = sorted({p["scan"] for p in passes})
        img = np.full((len(scans), n_bins), np.nan)
        for i, sc in enumerate(scans):
            wl = np.concatenate([p["wl"] for p in passes if p["scan"] == sc])
            y = np.concatenate([self._values(p, channel) for p in passes if p["scan"] == sc])
            ok = np.isfinite(y)
            if not np.any(ok):
                continue
            idx = np.clip(((wl[ok] - lo) / (hi - lo) * n_bins).astype(int), 0, n_bins - 1)
            sums = np.bincount(idx, weights=y[ok], minlength=n_bins)
            cnt = np.bincount(idx, minlength=n_bins)
            with np.errstate(invalid="ignore", divide="ignore"):
                img[i] = np.where(cnt > 0, sums / np.maximum(cnt, 1), np.nan)
        im = ax.imshow(np.ma.masked_invalid(img), aspect="auto", origin="lower", interpolation="nearest",
                       extent=[lo, hi, scans[0] - 0.5, scans[-1] + 0.5], cmap="viridis")
        self.fig.colorbar(im, ax=ax, label=self._ylabel(channel))
        ax.set_ylabel("Scan")
        if len(scans) <= 20:
            ax.set_yticks(scans)

    # -- saving ------------------------------------------------------------------------
    def save_as(self):
        sw = self.shown
        if sw is None or not sw.passes:
            self.msg.set("Nothing to save yet.", "warning")
            return
        path = filedialog.asksaveasfilename(
            parent=self.frame, title="Save sweep", defaultextension=".csv",
            filetypes=[("CSV", "*.csv")], initialfile=sw.file_stem() + ".csv",
            initialdir=savedir.initial_dir())
        if not path:
            return
        try:
            sw.write_csv(path)
            png = os.path.splitext(path)[0] + ".png"
            from qt3utils.applications.qt3microscope.theme import save_figure
            save_figure(self.fig, png, dpi=150)
            savedir.remember(os.path.dirname(path))
            self.msg.set(f"Saved {path} and {os.path.basename(png)}.")
        except OSError as e:
            self.msg.set(f"Could not save: {e}", "warning")

    def close(self):
        self._closing = True
        self._save_settings()
        if self.run is not None:
            self.run.stop_flag.set()
