"""
Scope strip: live count rate from the photon counter: the SPCM on the NI
DAQ (VQLM) or the SNSPD over Ethernet (TQLM), as the profile's scope
section says (see counters.py).

Formerly qdlscope: this is the qdlscope app (renamed qt3scope) placed in the
bottom strip of QT3 Microscope. Same controls (time per sample, raw counts,
Start, Pause, Reset, Save) and the same HDF5 file layout as qt3scope.

Samples are read on the hub's DAQ worker in short chunks (about 0.1 s each),
so the power panel and later the scans can use the DAQ in between.

Signal (behind the ⚙, 2026-12-18, from qt3scope's "Photodiode (AI1)"): the
photon counter, or one of the profile's photodiodes (power: and santec_sweep:
detectors), shown in volts. A photodiode is read on the DAQ worker in short
hardware-timed bursts, keeps running during scans (it doesn't use the
counter), pauses while a Santec sweep holds the analog inputs, and moves the
flip mirrors to its path first when it has one (path: photodiode, with
automatic mirrors on). The choice is remembered (qt3microscope_scope.json).
"""

import datetime
import logging
import os
import sys
import time
import tkinter as tk
from tkinter import filedialog, ttk

from qt3utils.applications.qt3microscope import counters
from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, RED, StatusLine, ToolTip
from qt3utils.applications.qt3microscope import savedir, statefiles
from qt3utils.applications.qt3microscope.util import qt3utils_version
from qt3utils.applications.qt3microscope.theme import C, save_figure

logger = logging.getLogger(__name__)

MAX_SAMPLES_TO_PLOT = 500
DEFAULT_PLOT_HEIGHT = 130  # pixels at 96 dpi; drag the bar above the scope to change it
LABEL_PT, TICK_PT = 7, 6  # small text so the strip can be thin
MAX_ALLOWED_SAMPLES = 1_000_000  # about 3 hours at 0.01 s per sample
CHUNK_S = 0.1  # how long one DAQ job samples before handing the DAQ back
AI_RATE_HZ = 10000.0  # photodiode signal: analog input sample rate
STATE_FILE = "qt3microscope_scope.json"


def read_ai_means(device, channel, per, k, rate_hz=AI_RATE_HZ):
    """One hardware-timed burst of per * k samples on one analog input; the
    mean of each block of per samples (k values, in volts)."""
    import nidaqmx  # imported here so the window still opens without NI-DAQmx
    from nidaqmx.constants import AcquisitionType

    n = per * k
    with nidaqmx.Task() as task:
        task.ai_channels.add_ai_voltage_chan(f"{device}/{channel}", min_val=-10.0, max_val=10.0)
        task.timing.cfg_samp_clk_timing(rate=rate_hz, sample_mode=AcquisitionType.FINITE, samps_per_chan=n)
        data = task.read(number_of_samples_per_channel=n, timeout=n / rate_hz + 2.0)
    data = [float(x) for x in (data if hasattr(data, "__len__") else [data])]
    return [sum(data[i * per:(i + 1) * per]) / per for i in range(k)]


def format_volts(v):
    return f"{v * 1000:.1f} mV" if abs(v) < 1 else f"{v:.3f} V"


def format_rate_short(value, is_rate):
    """1234567 -> '1.23 Mcts/s': three significant figures, for the status strip."""
    unit = "cts/s" if is_rate else "cts"
    for scale, prefix in ((1e6, "M"), (1e3, "k")):
        if abs(value) >= scale:
            v = value / scale
            digits = 2 if abs(v) < 10 else (1 if abs(v) < 100 else 0)
            return f"{v:.{digits}f} {prefix}{unit}"
    return f"{value:.0f} {unit}"


def format_rate(value, is_rate):
    """1234567 -> '1.235 M', for the big readout."""
    unit = "cts/s" if is_rate else "cts"
    for scale, prefix in ((1e6, "M"), (1e3, "k")):
        if abs(value) >= scale:
            return f"{value / scale:.3f} {prefix}{unit}"
    return f"{value:.0f} {unit}"


class _ScopeMessages(StatusLine):
    """Scope messages to the status bar, minus the routine ones (the button shows those)."""
    ROUTINE = ("Running", "Paused", "Starting...")

    def set(self, text, level=None):
        if str(text).strip() in self.ROUTINE:
            self._text = str(text)
            return
        super().set(text, level)


class ScopePanel:
    def __init__(self, section, hub, cfg, set_status=None, scale=1.0, photodiodes=None, chip=None):
        self.section = section
        # The section title and status chip name the photodiode while one is
        # the signal ("Scope — PDA50B2"), else the profile's labels.
        self.chip = chip
        self._counter_title = section.title_text
        self._counter_chip = chip.label_text if chip is not None else None
        self.hub = hub
        # A DAQ counter shares the DAQ worker with the power panel and stage; the
        # SNSPD is its own device, so its slow reads get their own worker.
        self.counter_worker = hub.worker("daq" if counters.is_daq_counter(cfg) else "counter")
        self.worker = self.counter_worker  # the photodiode signal uses the DAQ worker
        # Photodiodes the Signal dropdown offers: {name, label, device, channel, path}.
        self.photodiodes = [dict(p) for p in (photodiodes or []) if p.get("channel")]
        saved = statefiles.load(STATE_FILE).get("signal")
        self.pd = next((p for p in self.photodiodes if p["name"] == saved), None)
        self.cfg = cfg
        self.scale = scale
        self.set_status = set_status or (lambda value, color: None)
        self.counter = None
        self.running = False
        self._job_out = False
        self._closing = False
        self.data_x, self.data_y = [], []
        self.total_measurement_time = 0.0
        self.sample_time = float(cfg.get("sample_time", 0.01))
        self.get_rate = True
        self.timestamp = datetime.datetime.now()
        self.last_save_directory = None
        self._last_draw = 0.0
        self._after_stop = None
        self._build(section.body)
        self._enable_buttons()
        self._show_signal_names()
        hub.on_close(self.close)
        # Tools > Power meter can show the count rate (SPCM / SNSPD) as a source.
        self.readings = getattr(hub, "readings", None)
        if self.readings is not None:
            self.readings.declare("scope", self._meter_label(), self._meter_unit(), start=self.start,
                                  running=lambda: self.running, order=100)

    def _meter_label(self):
        if self.pd is not None:
            return f"Scope: {self.pd.get('label') or self.pd['name']}"
        return f"Scope: {counters.detector_name(self.cfg)}"

    def _meter_unit(self):
        return "V" if self.pd is not None else "cts/s" if self.get_rate else "cts"

    # -- GUI ---------------------------------------------------------------
    def _build(self, body):
        ctrl = ttk.Frame(body)
        ctrl.pack(side="left", fill="y", padx=(0, 10))
        # Compact, so the scope strip can be thin: reading, then settings on
        # one row, the four buttons on one row, and the message.
        self.rate_lbl = tk.Label(ctrl, text="--", font=("TkDefaultFont", 16, "bold"), fg=C.reading,
                                 width=13, anchor="w")
        self.rate_lbl.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(ctrl, text="Time per sample (s)").grid(row=1, column=0, sticky="w")
        self.sample_time_entry = ttk.Entry(ctrl, width=6)
        self.sample_time_entry.insert(0, f"{self.sample_time:g}")
        self.sample_time_entry.grid(row=1, column=1, sticky="w", padx=(4, 0))
        # Raw counts is behind the ⚙ (simplified 2026-12-02).
        self.raw_var = tk.IntVar(value=0)
        self.raw_check = ttk.Checkbutton(self.section.settings(), text="Raw counts (not counts per second)",
                                         variable=self.raw_var)
        self.raw_check.pack(anchor="w")
        self.signal_combo = None
        if self.photodiodes:
            row = ttk.Frame(self.section.settings())
            row.pack(anchor="w", pady=(2, 0))
            ttk.Label(row, text="Signal").pack(side="left")
            names = [self._counter_choice()] + [p["label"] for p in self.photodiodes]
            self.signal_var = tk.StringVar(value=self.pd["label"] if self.pd else names[0])
            self.signal_combo = ttk.Combobox(row, textvariable=self.signal_var, values=names,
                                             state="readonly", width=max(len(n) for n in names) + 1)
            self.signal_combo.pack(side="left", padx=(4, 0))
            self.signal_combo.bind("<<ComboboxSelected>>", lambda _e: self._signal_changed())
            ToolTip(self.signal_combo, "What the scope shows: the photon counter (counts), or a photodiode "
                    "on the DAQ (volts). Changes after Reset.")
        btns = ttk.Frame(ctrl)
        btns.grid(row=2, column=0, columnspan=3, sticky="w", pady=(3, 0))
        # One Start/Pause button; Reset and Save as icons with tooltips.
        self.start_btn = tk.Button(btns, text="Start", width=7, pady=3, bg=C.go, fg="white", activeforeground="white",
                                   font=("TkDefaultFont", 9, "bold"), command=self._start_or_pause)
        self.pause_btn = self.start_btn
        self.reset_btn = tk.Button(btns, text="↺", width=3, command=self.reset)
        self.save_btn = tk.Button(btns, text="⤓", width=3, command=self.save)
        ToolTip(self.reset_btn, "Reset: clear the trace (sample time and raw counts can change after this)")
        ToolTip(self.save_btn, "Save the trace (scope_YYYYMMDD_HHMMSS)")
        # sticky="ns": all three as tall as the tallest (the icon buttons'
        # symbol font is taller than the bold Start text).
        for i, b in enumerate((self.start_btn, self.reset_btn, self.save_btn)):
            b.grid(row=0, column=i, padx=1, sticky="ns")
        self.msg_var = _ScopeMessages(self.hub, "Scope", self.section)

        self.plot_frame = ttk.Frame(body)
        self.plot_frame.pack(side="left", fill="both", expand=True)
        self._build_plot()


    def _source_text(self):
        if self.pd is not None:
            return f"{self.pd['device']}/{self.pd['channel']}"
        return counters.source_text(self.cfg)

    def _counter_choice(self):
        return f"{counters.detector_name(self.cfg)} (photon counter)"

    def _signal_changed(self):
        if self.data_x or self.running or self._job_out:  # only after Reset
            self.signal_var.set(self.pd["label"] if self.pd else self._counter_choice())
            return
        label = self.signal_var.get()
        self._set_signal(next((p for p in self.photodiodes if p["label"] == label), None))
        # Picking a signal moves the flip mirrors to it (Kendall, 2026-12-21).
        flippers = getattr(self.hub, "flippers", None)
        if flippers is not None and not self.hub.blocked():
            flippers.move_to((self.pd or {}).get("path") or "counter")

    def follow_mirrors(self, pd, restart=False):
        """The flip mirrors now send the light to pd (None = the photon
        counter): show that as the Signal. A running trace restarts on the
        new signal (its old trace is cleared, as Reset does). restart: start
        afterwards even if stopped (after a photodiode scan that paused it)."""
        if self.signal_combo is None or self._closing:
            return
        if pd is not None:
            pd = next((p for p in self.photodiodes if p["name"] == pd.get("name")), None)
            if pd is None:
                return
        same = (self.pd or {}).get("name") == (pd or {}).get("name")
        if same:
            if restart and not self.running and not self._job_out:
                self.start(_mirrors_ready=True)
            return
        was = self.running or restart

        def switch():
            self.reset()
            self._set_signal(pd)
            self.msg_var.set(f"Signal follows the flip mirrors: {pd['name'] if pd else self._counter_choice()}")
            if was:
                self.start(_mirrors_ready=True)

        if self.running or self._job_out:
            self.running = False
            self._after_stop = switch
            if not self._job_out:
                self._next_chunk()
        else:
            switch()

    def _set_signal(self, pd):
        self.pd = pd
        self.signal_var.set(pd["label"] if pd else self._counter_choice())
        statefiles.update(STATE_FILE, {"signal": self.pd["name"] if self.pd else None}, what="scope signal")
        self.raw_check.configure(state="disabled" if self.pd else "normal")
        self._show_signal_names()
        self.set_status("—", GRAY)
        self._init_axes()
        if self.readings is not None:
            self.readings.declare("scope", self._meter_label(), self._meter_unit())

    def _show_signal_names(self):
        pd = self.pd
        self.section.set_title(f"Scope — {pd['name']}" if pd else self._counter_title)
        if self.chip is not None:
            self.chip.set_label(f"Scope - {pd['name']}" if pd else self._counter_chip)

    def _format(self, value, short=False):
        if self.pd is not None:
            return format_volts(value)
        return format_rate_short(value, self.get_rate) if short else format_rate(value, self.get_rate)

    def _build_plot(self):
        try:
            from matplotlib.figure import Figure
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        except ImportError as e:
            self.fig = None
            ttk.Label(self.plot_frame, text=f"No plot: {e}", foreground=RED).pack(anchor="w")
            return
        # Matplotlib reads IPython.version_info when it makes a canvas. The laser
        # panel loads qick on another thread, which imports IPython, so IPython
        # can be half-imported at this moment and lack version_info. Matplotlib
        # only needs it to skip an old-IPython fix, so give it a new version.
        ip = sys.modules.get("IPython")
        if ip is not None and not hasattr(ip, "version_info"):
            ip.version_info = (99, 0, 0)
        # Matplotlib scales the figure for high-resolution screens itself (its
        # device pixel ratio), so ask for 96 dpi here: 96 * scale would scale twice.
        self.fig = Figure(figsize=(8, 1.3), dpi=96)
        self.ax = self.fig.add_subplot(111)
        self._short_ylabel = False
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_frame)
        self.canvas.get_tk_widget().configure(height=int(DEFAULT_PLOT_HEIGHT * self.scale))
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.canvas.mpl_connect("resize_event", lambda e: self._place_axes())
        # On a high-resolution screen matplotlib resizes the widget when it is
        # first shown (device pixel ratio); put the asked-for height back.
        tkw = self.canvas.get_tk_widget()
        tkw.bind("<Map>", lambda e: tkw.after(50, lambda: self.set_plot_height(self.plot_height())), add="+")
        self._init_axes()
        self._place_axes()

    def set_plot_height(self, pixels):
        """Height of the plot in screen pixels (the drag bar above the scope)."""
        self._plot_height = int(pixels)
        if self.fig is not None:
            self.canvas.get_tk_widget().configure(height=self._plot_height)

    def plot_height(self):
        """The height the plot asks for in the main window (matplotlib changes the
        widget's own height when a popped-out window is resized)."""
        if self.fig is None:
            return None
        return getattr(self, "_plot_height", None) or int(DEFAULT_PLOT_HEIGHT * self.scale)

    def _place_axes(self):
        """Margins in points, not fractions, so the tick labels and axis labels
        fit at any plot size. When the plot is too short for the full y label,
        it shortens to the unit."""
        if self.fig is None:
            return
        pt = self.fig.dpi / 72.0
        w = self.fig.get_figwidth() * self.fig.dpi
        h = self.fig.get_figheight() * self.fig.dpi
        left, right, bottom, top = 46 * pt, 8 * pt, 27 * pt, 5 * pt
        if w <= left + right + 10 or h <= bottom + top + 10:
            return
        self.ax.set_position([left / w, bottom / h, (w - left - right) / w, (h - bottom - top) / h])
        # About 5 points per character at size 9, plus some room.
        short = len("Intensity (cts/s)") * 0.5 * LABEL_PT * pt > (h - bottom - top)
        if short != self._short_ylabel:
            self._short_ylabel = short
            self.ax.set_ylabel(self._ylabel(), fontsize=LABEL_PT)
        self.canvas.draw_idle()

    def _ylabel(self):
        if self.pd is not None:
            return "V" if getattr(self, "_short_ylabel", False) else "Voltage (V)"
        unit = "cts/s" if self.get_rate else "cts"
        return unit if getattr(self, "_short_ylabel", False) else f"Intensity ({unit})"

    def _init_axes(self):
        if self.fig is None:
            return
        self.ax.clear()
        self.ax.set_xlim(0, 5)
        self.ax.set_xlabel("Time (s)", fontsize=LABEL_PT)
        self.ax.set_ylabel(self._ylabel(), fontsize=LABEL_PT)
        self.ax.tick_params(labelsize=TICK_PT)
        self.ax.grid(alpha=0.3)
        self._plot_title()
        self.canvas.draw_idle()

    def _plot_title(self):
        """Detector and channel, in the plot's top left corner (was a line under the buttons)."""
        name = self.pd["name"] if self.pd is not None else counters.detector_name(self.cfg)
        self.ax.text(0.005, 0.97, f"{name} on {self._source_text()}",
                     transform=self.ax.transAxes, ha="left", va="top", fontsize=TICK_PT, color=C.faint)

    def _update_plot(self, force=False):
        if self.fig is None:
            return
        now = time.time()
        if not force and now - self._last_draw < 0.1:  # redraw at most 10 times a second
            return
        self._last_draw = now
        x = self.data_x[-MAX_SAMPLES_TO_PLOT:]
        y = self.data_y[-MAX_SAMPLES_TO_PLOT:]
        self.ax.clear()
        self.ax.plot(x, y, color=C.plot_line, linewidth=1.2)
        if len(x) > 1:
            self.ax.set_xlim(x[0], x[-1])
        self.ax.set_xlabel("Time (s)", fontsize=LABEL_PT)
        self.ax.set_ylabel(self._ylabel(), fontsize=LABEL_PT)
        self.ax.tick_params(labelsize=TICK_PT)
        self.ax.grid(alpha=0.3)
        self._plot_title()
        self.canvas.draw_idle()

    def _start_or_pause(self):
        if self.running:
            self.pause()
        else:
            self.start()

    def _set_buttons(self, start, pause, reset, save, settings):
        b = self.start_btn
        if pause:
            b.configure(text="Pause", bg=C.amber, activebackground=C.amber, fg="#000000",
                        activeforeground="#000000", state="normal")
        else:
            b.configure(text="Start", bg=C.go, activebackground=C.go, fg="white", activeforeground="white",
                        state="normal" if start else "disabled")
        for b, on in ((self.reset_btn, reset), (self.save_btn, save)):
            b.configure(state="normal" if on else "disabled")
        state = "normal" if settings else "disabled"
        self.sample_time_entry.configure(state=state)
        self.raw_check.configure(state="disabled" if self.pd is not None else state)
        if self.signal_combo is not None:
            self.signal_combo.configure(state="readonly" if settings else "disabled")

    def _enable_buttons(self):
        """Fresh state: no data yet."""
        self._set_buttons(start=True, pause=False, reset=False, save=False, settings=True)

    # -- actions -----------------------------------------------------------
    def blocked(self):
        """A reason (str) while a scan owns the counter (or, for a photodiode,
        a Santec sweep holds the analog inputs), or ""."""
        if self.pd is not None:
            from qt3utils.applications.qt3microscope.hub import ANALOG_IN
            return self.hub.holder(ANALOG_IN)
        return self.hub.blocked()

    def start(self, _mirrors_ready=False):
        if self.running or self._job_out:
            return
        if self.blocked():
            self.msg_var.set(self.blocked())
            return
        if not _mirrors_ready:
            go = lambda: self.start(_mirrors_ready=True)  # noqa: E731
            if self.pd is not None:
                # A photodiode behind the flip mirrors: move them to its path
                # first (automatic mirrors on), as the Santec sweep does.
                flippers = getattr(self.hub, "flippers", None)
                path = self.pd.get("path")
                if path and flippers is not None and path in getattr(flippers, "auto_targets", {}):
                    flippers.auto_switch(path, go, label=f"Auto: {path.capitalize()}")
                else:
                    go()
                return
            # Lets the flip mirrors move to the photon counter first (File >
            # Preferences) and the SNSPD temperature chip note it (hub.on_counting).
            self.hub.before_counting("The scope", go)
            return
        if not self.data_x:  # sample time and raw counts only change after Reset
            try:
                st = float(self.sample_time_entry.get())
            except ValueError:
                self.msg_var.set("Time per sample must be a number.")
                return
            if not 0.001 <= st <= 60:
                self.msg_var.set("Time per sample must be between 0.001 and 60 s.")
                return
            self.sample_time = st
            self.get_rate = self.pd is None and not bool(self.raw_var.get())
            self._init_axes()
        self.worker = self.hub.worker("daq") if self.pd is not None else self.counter_worker
        self.running = True
        self._zero_checked = False  # warn if the first read is 0 counts
        self._sat_warned = False  # photodiode: "saturated" window once per Start
        self._set_buttons(start=False, pause=True, reset=False, save=False, settings=False)
        self.msg_var.set("Starting...")
        self._job_out = True
        self.worker.submit("scope start", self._daq_start, self._started)

    def release_counter(self, callback):
        """Stop sampling (if running) so another tool can use the counter, then call callback(was_running)."""
        if self.pd is not None:  # a photodiode doesn't use the counter: keep going
            callback(False)
            return
        if self.running or self._job_out:
            was = self.running
            self.running = False
            self.msg_var.set("Paused for a scan")
            self._after_stop = lambda: callback(was)
            if not self._job_out:  # between chunks: nothing will call _next_chunk
                self._next_chunk()
        else:
            callback(False)

    def pause(self):
        if not self.running:
            return
        self.running = False  # the sampling chain stops after the current chunk
        self.msg_var.set("Paused")

    def reset(self):
        if self.running:
            return
        self.data_x, self.data_y = [], []
        self.total_measurement_time = 0.0
        self.rate_lbl.configure(text="--")
        self.section.set_summary("—")
        self._init_axes()
        self._enable_buttons()

    # -- DAQ jobs (run on the DAQ worker thread) -----------------------------
    def _daq_start(self):
        if self.pd is not None:
            t0 = self.data_x[-1] if self.data_x else 0.0
            return time.time() - t0
        if self.counter is None:
            self.counter = counters.make_counter(self.cfg, self.sample_time)
        self.counter.start()
        self.counter.configure_sample_time(sample_time=self.sample_time)
        if not hasattr(self.counter, "read_new_counts"):
            time.sleep(0.1)  # drain readings taken with the old sample time (as qt3scope does)
            for _ in range(5):
                try:
                    self.counter.sample_batch_counts()
                except Exception:
                    logger.debug("scope: draining old counts failed", exc_info=True)
        t0 = self.data_x[-1] if self.data_x else 0.0
        return time.time() - t0  # time origin so the trace continues after a pause

    def _ai_chunk(self, origin):
        """Photodiode: about CHUNK_S of samples (or one sample time, if longer)."""
        per = max(2, int(round(self.sample_time * AI_RATE_HZ)))
        k = max(1, int(round(CHUNK_S / self.sample_time)))
        means = read_ai_means(self.pd["device"], self.pd["channel"], per, k)
        end = time.time() - origin
        return [end - (k - 1 - i) * self.sample_time for i in range(k)], means

    def _daq_chunk(self, origin, scale):
        if self.pd is not None:
            return self._ai_chunk(origin)
        xs, ys = [], []
        if hasattr(self.counter, "read_new_counts"):
            # SNSPD: its reader thread keeps every line with its arrival time,
            # so take all the new ones at once, each at the time it came in.
            time.sleep(CHUNK_S)
            for wall, counts in self.counter.read_new_counts():
                xs.append(wall - origin)
                ys.append(float(counts) * scale)
            return xs, ys
        n = max(1, int(round(CHUNK_S / self.sample_time)))
        for _ in range(n):
            counts = self.counter.sample_batch_counts()
            xs.append(time.time() - origin)
            ys.append(float(counts) * scale)
        return xs, ys

    def _daq_stop(self):
        if self.pd is None and self.counter is not None:
            self.counter.stop()

    # -- results (on the Tk thread) ------------------------------------------
    def _started(self, ok, result):
        self._job_out = False
        if self._closing:
            return
        if not ok:
            self.running = False
            self.counter = None
            self._failed(result)
            return
        self._origin = result
        self._run_start = time.time()
        self.msg_var.set("Running")
        self.set_status("running", GREEN)
        self._next_chunk()

    def _next_chunk(self):
        if self._closing:
            return
        if self.running and self.pd is not None and self.blocked():
            self.running = False  # e.g. a Santec sweep took the analog inputs
            self.msg_var.set(f"Paused: {self.blocked()}")
        if not self.running:
            self._job_out = True
            self.worker.submit("scope stop", self._daq_stop, self._stopped)
            return
        scale = 1.0 / self.sample_time if self.get_rate else 1.0
        self._job_out = True
        origin = self._origin
        self.worker.submit("scope read", lambda: self._daq_chunk(origin, scale), self._chunk_done, quiet=True)

    def _chunk_done(self, ok, result):
        self._job_out = False
        if self._closing:
            return
        if not ok:
            self.running = False
            self._failed(result)
            self.worker.submit("scope stop", self._daq_stop, quiet=True)
            return
        xs, ys = result
        if ys and self.pd is None:
            first, self._zero_checked = not self._zero_checked, True
            if not (first and counters.warn_if_no_counts(self.plot_frame, ys, self.cfg, "scope run")):
                counters.clear_no_counts_warning(ys)
            counters.check_latched(self.plot_frame, ys, self.cfg, "scope run")
        saturated = bool(ys) and self.pd is not None and counters.saturated_count(ys, self.pd) > 0
        if saturated and not self._sat_warned:
            self._sat_warned = counters.warn_if_saturated(self.plot_frame, ys, self.pd, "scope run")
        self.data_x.extend(xs)
        self.data_y.extend(ys)
        if self.readings is not None and ys:
            origin = getattr(self, "_origin", None)
            self.readings.publish("scope", ys, times=[origin + x for x in xs] if origin is not None else None,
                                  label=self._meter_label(), unit=self._meter_unit())
        if ys:
            text = self._format(ys[-1])
            self.rate_lbl.configure(text=text)
            self.section.set_summary(text)
            self.set_status(self._format(ys[-1], short=True), RED if saturated else GREEN)
        self._update_plot()
        if len(self.data_x) > MAX_ALLOWED_SAMPLES:
            self.running = False
            self.msg_var.set(f"Stopped at the {MAX_ALLOWED_SAMPLES} sample limit. Save, then Reset.")
        self._next_chunk()

    def _stopped(self, ok, result):
        self._job_out = False
        if self._after_stop is not None:
            cb, self._after_stop = self._after_stop, None
            self.section.after(0, cb)
        self.total_measurement_time += time.time() - getattr(self, "_run_start", time.time())
        if self._closing:
            return
        self._update_plot(force=True)
        self._set_buttons(start=True, pause=False, reset=True, save=bool(self.data_x), settings=False)
        self.set_status("paused", GRAY)
        if not ok:
            self.msg_var.set(f"Stopping the counter failed: {result}")

    def _failed(self, err):
        self.msg_var.set(f"DAQ error: {err}")
        self.section.set_summary("DAQ error")
        self.set_status("error", RED)
        has_data = bool(self.data_x)
        self._set_buttons(start=True, pause=False, reset=has_data, save=has_data, settings=not has_data)

    # -- saving (same layout as qt3scope) --------------------------------------
    def save(self):
        if self.running or not self.data_x:
            return
        default_name = f'scope_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}'
        afile = filedialog.asksaveasfilename(
            filetypes=[("Image with dataset", "*.png"), ("Dataset", "*.hdf5")],
            initialfile=default_name + ".png", initialdir=savedir.initial_dir())
        if not afile:
            return
        folder, name = os.path.split(afile)
        stem, ext = os.path.splitext(name)
        self.last_save_directory = folder
        savedir.remember(folder)
        try:
            if ext.lower() == ".png" and self.fig is not None:
                self._update_plot(force=True)
                save_figure(self.fig, os.path.join(folder, stem + ".png"), dpi=300)
            self._save_hdf5(os.path.join(folder, stem + ".hdf5"), stem)
            self.msg_var.set(f"Saved {stem} in {folder}")
        except Exception as e:
            logger.exception("save failed")
            self.msg_var.set(f"Save failed: {e}")

    def _save_hdf5(self, path, stem):
        import h5py
        import numpy as np
        with h5py.File(path, "w") as df:
            ds = df.create_dataset("file_metadata", data=np.array(
                ["application", "qt3utils_version", "timestamp", "original_name"], dtype="S"))
            ds.attrs["application"] = "qt3utils.qt3scope"
            ds.attrs["qt3utils_version"] = qt3utils_version()
            ds.attrs["timestamp"] = self.timestamp.strftime("%Y-%m-%d %H:%M:%S")
            ds.attrs["original_name"] = stem
            if self.pd is not None:
                ds.attrs["signal_source"] = "photodiode"
                ds.attrs["detector"] = self.pd["name"]
                ds.attrs["channel"] = self._source_text()
            else:
                ds.attrs["signal_source"] = "counter" if counters.is_daq_counter(self.cfg) else "snspd"
            ds = df.create_dataset("scan_settings/sample_time", data=self.sample_time)
            ds.attrs["units"] = "seconds"
            ds.attrs["description"] = "Time that the DAQ integrates counts over."
            ds = df.create_dataset("scan_settings/is_rate", data=self.get_rate)
            ds.attrs["units"] = "None"
            ds.attrs["description"] = "Boolean; if the recorded data is the rate."
            ds = df.create_dataset("data/sample_timestamps", data=self.data_x)
            ds.attrs["units"] = "seconds"
            ds.attrs["description"] = "Timestamp of each sample relative to the start of the sampling."
            ds = df.create_dataset("data/intensity", data=self.data_y)
            ds.attrs["units"] = ("volts" if self.pd is not None
                                 else "counts per second" if self.get_rate else "counts")
            ds.attrs["description"] = "Intensity of samples."
            ds = df.create_dataset("data/total_measurement_time", data=self.total_measurement_time)
            ds.attrs["units"] = "seconds"
            ds.attrs["description"] = "Total time in seconds that samples were taken (not including pauses)."

    def close(self):
        """Stop the counter so the DAQ task is released when the window closes."""
        self._closing = True
        self.running = False
        if self.counter is not None:
            self.counter_worker.submit("scope stop", self.counter.stop, quiet=True)
