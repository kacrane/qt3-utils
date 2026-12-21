"""
Critical current check tab (TQLM, Kendall 2026-12-18), opened from the SNSPD
drawer section. It does what the driver's IV curve web page (/ivcurve) does,
for the scope's channel only:

  - IV scan: Start, Stop and Increment (µA) and Integration (ms), ▶/■. The
    driver sweeps the bias and records the monitor voltage (left plot,
    "Mon. (V)") and the counts (right plot) at each step. As on the web page,
    the driver runs the scan on all of its channels at once; this tab shows
    the scope's channel. The bias goes back to its value when the scan ends.
  - Save…: the channel's scan as a CSV (bias µA, monitor V, counts).
  - Automatic bias finder: the dark counts (Hz) wanted for the channel,
    Search/Stop, the bias the driver found, and "Use found bias".

While a scan or a search runs the photon counter is claimed, so the scope
and the scans wait (they would read the swept bias). Close the tab with
"Close tab" or a middle-click on it.
"""

import csv
import json
import logging
import os
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from qt3utils.applications.qt3microscope import savedir
from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import StatusLine, ToolTip

VIEW_FILE = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope_snspd_iv.json")


def _load_view():
    try:
        with open(VIEW_FILE) as f:
            v = json.load(f)
        return {"cps": bool(v.get("cps", False)), "log": bool(v.get("log", False))}
    except Exception:
        return {"cps": False, "log": False}


def _save_view(view):
    try:
        os.makedirs(os.path.dirname(VIEW_FILE), exist_ok=True)
        with open(VIEW_FILE, "w") as f:
            json.dump(view, f)
    except Exception:
        logging.getLogger(__name__).debug("could not save %s", VIEW_FILE, exc_info=True)

logger = logging.getLogger(__name__)

TAB_TEXT = "  Critical current  "
POLL_MS = 1000


class CriticalCurrentTab:
    def __init__(self, panel):
        self.panel = panel
        self.hub = panel.hub
        self.host, self.port, self.ch = panel.host, panel.port, panel.channel
        root = panel.section.body.winfo_toplevel()
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        self.notebook = getattr(self.hub, "notebook", None)
        if self.notebook is not None:
            self.win = ttk.Frame(self.notebook)
            pages = getattr(self.hub, "tab_pages", {}) or {}
            after = pages.get("XYZ Optimization") or pages.get("Line scan")
            index = "end"
            if after is not None:
                try:
                    i = self.notebook.index(after) + 1
                    if i < self.notebook.index("end"):
                        index = i
                except tk.TclError:
                    pass
            self.notebook.insert(index, self.win, text=TAB_TEXT)
            self.notebook.select(self.win)
            self._middle = self.notebook.bind("<Button-2>", self._middle_click, add="+")
        else:
            self.win = tk.Toplevel(root)
            self.win.title(f"SNSPD critical current check (channel {self.ch})")
            self.win.configure(bg=C.bg)
            self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.worker = self.hub.worker("snspd control")  # same worker as the section: one at a time
        self.iv, self.ic = [], []
        self.mode = None       # "scan" or "search" while one runs
        self._claim = None
        self._seen_running = False
        self._poll_job = None
        self._closed = False
        self._dark_all = None  # the driver's dark count list (all channels)
        self._bias_before = None  # every channel's bias before an IV scan, put back after it
        self.found = None
        self._zoomed = False   # x range from the count onset to Ic (Zoom button)
        self._period_ms = None  # integration of the scan shown (for counts/s)
        view = _load_view()     # counts/s and log toggles, remembered
        self.cps_var = tk.BooleanVar(value=view["cps"])
        self.log_var = tk.BooleanVar(value=view["log"])
        self._build()
        self._load()

    def px(self, v):
        return int(round(v * self.scale))

    # -- layout -----------------------------------------------------------------
    def _build(self):
        body = ttk.Frame(self.win, padding=self.px(10))
        body.pack(fill="both", expand=True)
        head = ttk.Frame(body)
        head.pack(fill="x")
        ttk.Label(head, text=f"SNSPD critical current check — channel {self.ch}",
                  font=("TkDefaultFont", 12, "bold")).pack(side="left")
        close_btn = ttk.Button(head, text="Close tab", command=self.close)
        close_btn.pack(side="right")
        ToolTip(close_btn, "Closes this tab (also: middle-click the tab). The SNSPD section opens it again.")

        plots = ttk.Frame(body)
        plots.pack(fill="both", expand=True, pady=(self.px(8), self.px(8)))
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        self.fig = Figure(figsize=(9, 3.4), dpi=96)
        self.ax_iv = self.fig.add_subplot(1, 2, 1)
        self.ax_ic = self.fig.add_subplot(1, 2, 2)
        # The critical current, shared by both plots, under them (Kendall 2026-12-21).
        ic_row = ttk.Frame(plots)
        ic_row.pack(side="bottom", pady=(self.px(2), 0))
        self.ic_label = tk.Label(ic_row, text="", font=("TkDefaultFont", 12, "bold"), bg=C.bg, fg=C.accent)
        self.ic_label.pack(side="left")
        self.range_label = tk.Label(ic_row, text="", font=("TkDefaultFont", 11, "bold"), bg=C.bg, fg=C.green)
        self.range_label.pack(side="left", padx=(self.px(14), 0))
        ToolTip(self.range_label, "Suggested bias (green band): from where the counts reach 90 % of their "
                                  "plateau (or 85 % of Ic if they never level off) up to 95 % of Ic.")
        self.zoom_btn = ttk.Button(ic_row, text="Zoom to Ic", command=self.toggle_zoom, state="disabled", width=11)
        self.zoom_btn.pack(side="left", padx=(self.px(10), 0))
        for text, var, tip in (("Counts/s", self.cps_var, "Show the counts per second (counts / integration "
                                                          "time), so scans with different integration times compare."),
                               ("Log scale", self.log_var, "Log scale for the counts plot: shows the dark counts "
                                                           "and the rise of a strong signal better.")):
            cb = ttk.Checkbutton(ic_row, text=text, variable=var, command=self._view_changed)
            cb.pack(side="left", padx=(self.px(10), 0))
            ToolTip(cb, tip)
        ToolTip(self.zoom_btn, "Show the bias range from where the counts start to rise up to the critical "
                               "current (or the end of the scan), on both plots, and put that range in Start and "
                               "Stop so it can be scanned again. Press again for the full range.\n"
                               "Right-click a plot to set the bias anywhere on it.")
        self.canvas = FigureCanvasTkAgg(self.fig, master=plots)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("figure_leave_event", self._hide_hover)
        self.canvas.mpl_connect("button_press_event", self._on_click)
        self._draw()

        scan = ttk.LabelFrame(body, text="IV scan", padding=(8, 4, 8, 6))
        scan.pack(fill="x")
        self.vars = {}
        for col, (key, label, step, width) in enumerate((("IVScanStart", "Start (µA)", 1.0, 7),
                                                         ("IVScanEnd", "Stop (µA)", 1.0, 7),
                                                         ("IVScanIncrement", "Increment (µA)", 0.1, 7),
                                                         ("InptMeasurementPeriod", "Integration (ms)", 10, 7))):
            ttk.Label(scan, text=label).grid(row=0, column=col, sticky="w", padx=(0, 10))
            var = tk.StringVar(value="")
            box = ttk.Spinbox(scan, from_=0 if key != "IVScanIncrement" else -100, to=60000 if "Period" in key
                              else 100, increment=step, width=width, textvariable=var)
            box.grid(row=1, column=col, sticky="w", padx=(0, 10))
            self.vars[key] = var
        self.scan_btn = tk.Button(scan, text="▶ Scan", width=9, bg=C.go, fg="white", activebackground=C.go,
                                  activeforeground="white", command=self.toggle_scan)
        self.scan_btn.grid(row=1, column=4, padx=(6, 6))
        ToolTip(self.scan_btn, "Start (or stop) the driver's IV scan with these settings. The driver sweeps "
                               "every channel; this tab shows channel %d." % self.ch)
        self.save_btn = ttk.Button(scan, text="Save…", command=self.save_csv)
        self.save_btn.grid(row=1, column=5)
        ToolTip(self.save_btn, f"Save channel {self.ch}'s scan as a CSV (bias, monitor voltage, counts).")
        ttk.Button(scan, text="Read last scan", command=self._load_history).grid(row=1, column=6, padx=(6, 0))
        fit_row = ttk.Frame(scan)  # second row, so the scan row fits a narrow window
        fit_row.grid(row=2, column=4, columnspan=5, sticky="w", padx=(6, 0), pady=(4, 0))
        self.ic_btn = ttk.Button(fit_row, text="Set bias to Ic", command=self.use_ic, state="disabled")
        self.ic_btn.pack(side="left")
        ToolTip(self.ic_btn, f"Set channel {self.ch}'s bias to the fitted critical current (needs a scan "
                             "that switched). Biasing right at Ic can latch the detector.")

        auto = ttk.LabelFrame(body, text="Automatic bias current finder", padding=(8, 4, 8, 6))
        auto.pack(fill="x", pady=(self.px(8), 0))
        ttk.Label(auto, text="Dark counts (Hz)").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Label(auto, text="Found bias (µA)").grid(row=0, column=1, sticky="w", padx=(0, 10))
        self.dark_var = tk.StringVar(value="")
        ttk.Spinbox(auto, from_=0, to=1e7, increment=5, width=9, textvariable=self.dark_var).grid(
            row=1, column=0, sticky="w", padx=(0, 10))
        self.found_var = tk.StringVar(value="—")
        ttk.Label(auto, textvariable=self.found_var, font=("TkDefaultFont", 10, "bold")).grid(
            row=1, column=1, sticky="w", padx=(0, 10))
        self.search_btn = ttk.Button(auto, text="Search", command=self.toggle_search)
        self.search_btn.grid(row=1, column=2, padx=(0, 6))
        self.use_btn = ttk.Button(auto, text="Use found bias", command=self.use_found, state="disabled")
        self.use_btn.grid(row=1, column=3)
        ttk.Label(auto, text="Make sure the detector sees no light during the search.",
                  foreground=C.faint).grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        self.msg = StatusLine(self.hub, "Critical current")
        self.status = ttk.Label(body, text="", foreground=C.muted)
        self.status.pack(anchor="w", pady=(self.px(6), 0))

    def _say(self, text, level="info", log=True):
        self.status.configure(text=text, foreground=C.red if level == "warning" else C.muted)
        if log:
            self.msg.set(text, level)  # also to the Log

    def _draw(self):
        from qt3utils.applications.qt3microscope.panels.snspd_fit import (counts_shape, critical_current,
                                                                          suggested_range, zoom_range)
        fit = critical_current(self.iv, self.ic)
        shape = counts_shape(self.ic, fit["ic"])
        self.fit, self.shape = fit, shape
        good = suggested_range(fit, shape, self.panel.step or 0.05)
        self.suggested = good
        all_x = [p[0] for p in list(self.iv) + list(self.ic)]
        zoom = zoom_range(fit, shape, min(all_x), max(all_x)) if all_x else None
        self._zoom_range = zoom
        self._full_range = (min(all_x), max(all_x)) if all_x else None
        if hasattr(self, "zoom_btn"):
            if zoom is None:
                self._zoomed = False
            self.zoom_btn.configure(state="normal" if zoom else "disabled",
                                    text="Full range" if self._zoomed else "Zoom to Ic")
        if hasattr(self, "ic_btn"):
            ok = fit["ic"] is not None and not self.mode
            self.ic_btn.configure(state="normal" if ok else "disabled",
                                  text=f"Set bias to Ic ({fit['ic']:.2f} µA)" if fit["ic"] is not None
                                  else "Set bias to Ic")
        self._series = {}
        cps = self.cps_var.get() and bool(self._period_ms)
        log = self.log_var.get()
        ic_pts = [(x, y * 1000.0 / self._period_ms) for x, y in self.ic] if cps else self.ic
        if log:  # 0 has no place on a log axis (dark gaps, after the switch)
            ic_pts = [(x, y) for x, y in ic_pts if y > 0]
        for ax, pts, title, ylabel in ((self.ax_iv, self.iv, "Critical current check", "Mon. (V)"),
                                       (self.ax_ic, ic_pts, "Counts vs. bias current",
                                        "Counts/s" if cps else "Counts")):
            ax.clear()
            ax.set_title(title, fontsize=10)
            ax.set_xlabel("Bias current (µA)", fontsize=9)
            ax.set_ylabel(ylabel, fontsize=9)
            ax.tick_params(labelsize=8)
            ax.grid(True, alpha=0.3)
            if ax is self.ax_ic and log:
                ax.set_yscale("log")  # zero counts (after the switch) are left out
            if pts:
                xs, ys = zip(*sorted(pts))
                ax.plot(xs, ys, ".-", color="deeppink", ms=3, lw=1)
                self._series[ax] = (xs, ys, ylabel)
            bias = self.panel.bias
            if bias is not None:
                ax.axvline(bias, color="gray", lw=0.8, ls="--")
            if good is not None:
                ax.axvspan(good[0], good[1], color=C.green, alpha=0.18, lw=0)
            if fit["ic"] is not None:  # the line on both plots; the value is under them
                ax.axvline(fit["ic"], color="#2e9dff", lw=1.6)
            if ax is self.ax_ic and shape["onset"] is not None:
                ax.axvline(shape["onset"], color=C.muted, lw=0.9, ls=":")
                ax.text(shape["onset"], 0.5, f" onset {shape['onset']:.2f} µA", transform=ax.get_xaxis_transform(),
                        rotation=90, ha="right", va="center", fontsize=8, color=C.muted)
            if self._zoomed and zoom:
                ax.set_xlim(zoom)
                xs_ = self._series.get(ax)
                if xs_:
                    inside = [y for x, y in zip(xs_[0], xs_[1]) if zoom[0] <= x <= zoom[1]]
                    if ax is self.ax_ic and log:
                        pos = [y for y in inside if y > 0]
                        if pos:
                            ax.set_ylim(min(pos) / 1.5, max(pos) * 1.5)
                    elif inside:
                        lo, hi = min(inside), max(inside)
                        pad = 0.06 * (hi - lo or 1.0)
                        ax.set_ylim(lo - pad, hi + pad)
        if log and not (self._zoomed and zoom) and self.iv:
            self.ax_ic.set_xlim(self.ax_iv.get_xlim())  # same bias range though the 0s are left out
        if hasattr(self, "ic_label"):
            if fit["ic"] is not None:
                self.ic_label.configure(text=f"Ic = {fit['ic']:.2f} ± {fit['err']:.2f} µA", fg="#2e9dff")
            elif fit["max_bias"] is not None:
                self.ic_label.configure(text=f"Ic > {fit['max_bias']:.2f} µA (no switch in this scan)",
                                        fg=C.orange)
            else:
                self.ic_label.configure(text="")
            self.range_label.configure(text=f"Suggested bias {good[0]:.2f} to {good[1]:.2f} µA" if good else "")
        # Hover: a line at the cursor on both plots and its bias value.
        self._hover = []
        for ax in (self.ax_iv, self.ax_ic):
            lim = ax.get_xlim()
            line = ax.axvline(lim[0], color="#888888", lw=0.8, visible=False)
            ax.set_xlim(lim)  # the hidden line must not widen the axis
            label = ax.text(0.98, 0.04, "", transform=ax.transAxes, ha="right", va="bottom", fontsize=9,
                            visible=False, color=C.plot_text,
                            bbox=dict(boxstyle="round,pad=0.2", fc=C.tooltip, ec=C.faint))
            self._hover.append((ax, line, label))
        self.fig.tight_layout()
        self.canvas.draw_idle()

    def _hide_hover(self, _event=None):
        for _ax, line, label in getattr(self, "_hover", []):
            line.set_visible(False)
            label.set_visible(False)
        self.canvas.draw_idle()

    def _on_motion(self, event):
        hov = getattr(self, "_hover", [])
        if not hov:
            return
        x = event.xdata if event.inaxes in (self.ax_iv, self.ax_ic) else None
        for ax, line, label in hov:
            if x is None:
                line.set_visible(False)
                label.set_visible(False)
                continue
            line.set_xdata([x, x])
            line.set_visible(True)
            text = f"{x:.2f} µA"
            series = self._series.get(ax)
            if series:  # the nearest data point only (Kendall 2026-12-21)
                xs, ys, name = series
                j = min(range(len(xs)), key=lambda k: abs(xs[k] - x))
                unit = " V" if "V" in name else ""
                text = f"{xs[j]:.2f} µA: {ys[j]:.4g}{unit}"
            label.set_text(text)
            label.set_visible(True)
        self.canvas.draw_idle()

    # -- driver -------------------------------------------------------------------
    def _load(self):
        from qt3utils.hardware.singlequantum import websq_bias as wb

        def job():
            vals = {k: wb.request(self.host, self.port, k) for k in
                    ("IVScanStart", "IVScanEnd", "IVScanIncrement", "InptMeasurementPeriod",
                     "DarkCountsAutoIV", "BiasCurrentAutoIV", "IVScanEnable", "StartAutoIV")}
            vals["history"] = wb.iv_history(self.host, self.port, self.ch)
            return vals
        self._say("Reading the driver's IV settings…", log=False)
        self.worker.submit("read SNSPD IV settings", job, self._loaded)

    def _loaded(self, ok, vals):
        if self._closed:
            return
        if not ok:
            self._say(f"Could not read the driver: {vals!r}", "warning")
            return
        for key, var in self.vars.items():
            if vals.get(key) is not None:
                var.set(str(vals[key]))
        if not self.vars["InptMeasurementPeriod"].get():
            self.vars["InptMeasurementPeriod"].set("100")
        if self._period_ms is None:  # the driver's period now: the last scan's, unless something changed it since
            try:
                self._period_ms = float(vals.get("InptMeasurementPeriod")) or None
            except (TypeError, ValueError):
                pass
        dark = vals.get("DarkCountsAutoIV")
        if isinstance(dark, list):
            self._dark_all = dark
            if len(dark) >= self.ch:
                self.dark_var.set(f"{float(dark[self.ch - 1]):.0f}")
        self._show_found(vals.get("BiasCurrentAutoIV"))
        self.iv, self.ic = vals["history"]
        self._draw()
        missing = [k for k in self.vars if vals.get(k) is None]
        self._say("Ready." + (f" The driver did not give {', '.join(missing)}." if missing else "")
                  + (" Last scan loaded." if self.iv or self.ic else ""))
        if vals.get("IVScanEnable") is True or vals.get("StartAutoIV") is True:
            self._say("The driver is already running a scan or search (started elsewhere).", "warning")

    def _load_history(self):
        from qt3utils.hardware.singlequantum.websq_bias import iv_history
        self.worker.submit("read SNSPD IV history", lambda: iv_history(self.host, self.port, self.ch),
                           self._history_done)

    def _history_done(self, ok, result):
        if self._closed:
            return
        if ok:
            self.iv, self.ic = result
            self._draw()
            if not self.mode:
                self._say(f"Last scan: {len(self.iv)} IV points, {len(self.ic)} count points.")
        else:
            self._say(f"Could not read the scan: {result!r}", "warning")

    def _show_found(self, found):
        try:
            self.found = float(found[self.ch - 1]) if isinstance(found, list) else None
        except (IndexError, TypeError, ValueError):
            self.found = None
        if self.found:
            self.found_var.set(f"{self.found:.2f}")
            self.use_btn.configure(state="normal")
        else:
            self.found = None
            self.found_var.set("—")
            self.use_btn.configure(state="disabled")

    # -- claim the counter ------------------------------------------------------
    def _take_counter(self, reason):
        from qt3utils.applications.qt3microscope.hub import COUNTER
        scope = self.panel.scope
        if scope is not None and getattr(scope, "running", False):
            self._say("Stop the scope first: it reads the SNSPD.", "warning")
            return False
        held = self.hub.holder(COUNTER)
        if held:
            self._say(f"Wait: {held}", "warning")
            return False
        self._claim = self.hub.claim(reason, COUNTER)
        return self._claim is not None

    def _free_counter(self):
        if self._claim is not None:
            self._claim.release()
            self._claim = None
        from qt3utils.hardware.singlequantum.websq_bias import forget_period
        forget_period(self.host, self.port)

    # -- IV scan ------------------------------------------------------------------
    def toggle_scan(self):
        if self.mode == "scan":
            self._stop("scan")
            return
        if self.mode:
            return
        try:
            start, end, inc = (float(self.vars[k].get()) for k in ("IVScanStart", "IVScanEnd", "IVScanIncrement"))
            period = int(float(self.vars["InptMeasurementPeriod"].get()))
        except ValueError:
            self._say("Start, Stop, Increment and Integration must be numbers.", "warning")
            return
        if inc == 0 or (end - start) / inc <= 0:
            self._say("The Increment must step from Start toward Stop.", "warning")
            return
        if not 10 <= period <= 60000:
            self._say("Integration must be 10 to 60000 ms.", "warning")
            return
        if not self._take_counter("An SNSPD IV scan is running."):
            return
        from qt3utils.hardware.singlequantum import websq_bias as wb

        def job():
            before = wb.request(self.host, self.port, "BiasCurrent")
            if not isinstance(before, list):
                raise RuntimeError(f"could not read the bias currents first ({before!r})")
            self._bias_before = [float(b) for b in before]
            wb.set_value(self.host, self.port, "IVScanStart", start)
            wb.set_value(self.host, self.port, "IVScanEnd", end)
            wb.set_value(self.host, self.port, "IVScanIncrement", inc)
            wb.set_period(self.host, self.port, period)
            return wb.iv_scan(self.host, self.port, True)
        self.mode, self._seen_running, self._started = "scan", False, time.monotonic()
        self._period_ms = period
        self.iv, self.ic = [], []
        self._draw()
        self._buttons()
        self._say(f"IV scan {start:g} to {end:g} µA in {inc:g} µA steps, {period} ms each…")
        self.worker.submit("start SNSPD IV scan", job, self._started_done)

    def _started_done(self, ok, result):
        if self._closed:
            return
        if not ok:
            self._finish(f"Could not start: {result!r}", "warning")
            return
        self._poll_job = self.win.after(POLL_MS, self._poll)

    def _poll(self):
        self._poll_job = None
        if self._closed or not self.mode:
            return
        from qt3utils.hardware.singlequantum import websq_bias as wb
        mode = self.mode

        def job():
            if mode == "scan":
                return wb.request(self.host, self.port, "IVScanEnable"), wb.iv_history(self.host, self.port, self.ch)
            return wb.request(self.host, self.port, "StartAutoIV"), wb.request(self.host, self.port,
                                                                                  "BiasCurrentAutoIV")
        self.worker.submit("poll SNSPD IV", job, self._polled, quiet=True)

    def _polled(self, ok, result):
        if self._closed or not self.mode:
            return
        if not ok:
            self._say(f"Lost the driver: {result!r}", "warning")
            self._poll_job = self.win.after(POLL_MS, self._poll)
            return
        running, data = result
        if self.mode == "scan":
            self.iv, self.ic = data
            self._draw()
            self._say(f"IV scan running: {len(self.iv)} points.", log=False)
        else:
            self._show_found(data)
        if running is True:
            self._seen_running = True
        elapsed = time.monotonic() - self._started
        # Done once the driver says so (or never said it ran, after a few seconds).
        if running is False and (self._seen_running or elapsed > 5):
            what = "IV scan" if self.mode == "scan" else "Bias search"
            self._finish(f"{what} finished." + (f" Found {self.found:.2f} µA." if self.mode == "search"
                                                and self.found else ""))
            return
        self._poll_job = self.win.after(POLL_MS, self._poll)

    def _stop(self, mode):
        from qt3utils.hardware.singlequantum import websq_bias as wb
        fn = wb.iv_scan if mode == "scan" else wb.auto_bias
        self._say("Stopping…")
        self.worker.submit("stop SNSPD IV", lambda: fn(self.host, self.port, False),
                           lambda ok, r: self._finish("Stopped." if ok else f"Stop failed: {r!r}",
                                                      "info" if ok else "warning"))

    def _finish(self, text, level="info"):
        if self._poll_job is not None:
            try:
                self.win.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        was = self.mode
        self.mode = None
        before, self._bias_before = self._bias_before, None
        if was == "scan" and before:
            self._restore(before, text, level)
            return
        self._free_counter()
        if self._closed:
            return
        self._buttons()
        self._say(text, level)
        self.panel.read_now()  # the bias as the driver left it

    def _restore(self, before, text, level):
        """The driver leaves the bias at 0 after its IV scan: put every channel back."""
        from qt3utils.hardware.singlequantum.websq_bias import restore_bias, iv_scan
        ch = self.ch

        def job():
            for _ in range(20):  # make sure the driver's scan has really ended
                from qt3utils.hardware.singlequantum.websq_bias import request
                if request(self.host, self.port, "IVScanEnable") is not True:
                    break
                iv_scan(self.host, self.port, False)
                time.sleep(0.5)
            return restore_bias(self.host, self.port, before)

        def done(ok, back):
            self._free_counter()
            if ok and isinstance(back, list) and len(back) >= ch:
                bad = [i + 1 for i, (b, w) in enumerate(zip(back, before)) if abs(float(b) - w) > 0.005]
                note = (f" Bias put back (channel {ch}: {float(back[ch - 1]):.2f} µA)." if not bad else
                        f" Could not put back the bias of channel(s) {', '.join(map(str, bad))}: check the SNSPD.")
                lvl = level if not bad else "warning"
            else:
                note, lvl = f" Could not put the bias back ({back!r}): check the SNSPD section.", "warning"
            if not self._closed:
                self._buttons()
                self._say(text + note, lvl)
                self._load_history()
            else:
                self.hub.post("SNSPD", text + note, lvl)
            self.panel.read_now()
        self._say(text + " Putting the bias back…", log=False)
        self.worker.submit("restore SNSPD bias", job, done)

    def _buttons(self):
        scanning, searching = self.mode == "scan", self.mode == "search"
        self.scan_btn.configure(text="■ Stop" if scanning else "▶ Scan",
                                bg=C.stop if scanning else C.go, activebackground=C.stop if scanning else C.go,
                                state="normal" if not searching else "disabled")
        self.search_btn.configure(text="Stop" if searching else "Search",
                                  state="normal" if not scanning else "disabled")
        has_ic = (getattr(self, "fit", None) or {}).get("ic") is not None
        self.ic_btn.configure(state="normal" if has_ic and not self.mode else "disabled")

    # -- bias finder --------------------------------------------------------------
    def toggle_search(self):
        if self.mode == "search":
            self._stop("search")
            return
        if self.mode:
            return
        try:
            dark = float(self.dark_var.get())
        except ValueError:
            self._say("Dark counts must be a number.", "warning")
            return
        if not messagebox.askokcancel("Bias current finder", "Make sure the SNSPD sees no light (laser off "
                                      "or blocked), then press OK to search.", parent=self.win):
            return
        if not self._take_counter("An SNSPD bias search is running."):
            return
        from qt3utils.hardware.singlequantum import websq_bias as wb
        ch = self.ch

        def job():
            arr = wb.request(self.host, self.port, "DarkCountsAutoIV")
            if not isinstance(arr, list) or len(arr) < ch:
                n = wb.request(self.host, self.port, "NumberOfDetectors") or ch
                arr = [0.0] * max(int(n), ch)
            arr = [float(a) for a in arr]
            arr[ch - 1] = dark
            wb.set_value(self.host, self.port, "DarkCountsAutoIV", arr)
            return wb.auto_bias(self.host, self.port, True)
        self.mode, self._seen_running, self._started = "search", False, time.monotonic()
        self._buttons()
        self._say(f"Searching for the bias that gives {dark:g} dark counts/s…")
        self.worker.submit("start SNSPD bias search", job, self._started_done)

    def _view_changed(self):
        _save_view({"cps": self.cps_var.get(), "log": self.log_var.get()})
        if self.cps_var.get() and not self._period_ms:
            self._say("Counts/s needs the scan's integration time; read it from the driver or run a scan.",
                      "warning", log=False)
        self._draw()

    def toggle_zoom(self):
        """Zoom to Ic / Full range, and put that range in Start and Stop so it can be scanned again."""
        self._zoomed = not self._zoomed
        rng = self._zoom_range if self._zoomed else self._full_range
        if rng and not self.mode:
            step = self.panel.step or 0.05
            lo = max(0.0, round(round(rng[0] / step) * step, 3))
            hi = round(round(rng[1] / step) * step, 3)
            self.vars["IVScanStart"].set(f"{lo:g}")
            self.vars["IVScanEnd"].set(f"{hi:g}")
        self._draw()

    # -- right click on a plot: set the bias there --------------------------------
    def _on_click(self, event):
        if event.button != 3 or event.inaxes not in (self.ax_iv, self.ax_ic) or event.xdata is None:
            return
        step = self.panel.step or 0.05
        ua = max(0.0, round(round(event.xdata / step) * step, 3))
        menu = tk.Menu(self.canvas.get_tk_widget(), tearoff=0)
        busy = bool(self.mode)
        menu.add_command(label=f"Set bias to {ua:.2f} µA" + (" (wait for the scan)" if busy else ""),
                         state="disabled" if busy else "normal", command=lambda: self._set_bias_at(ua))
        try:
            menu.tk_popup(self.win.winfo_pointerx(), self.win.winfo_pointery())
        finally:
            menu.grab_release()

    def _set_bias_at(self, ua):
        if self.mode:
            return
        self._say(f"Setting channel {self.ch} bias to {ua:.2f} µA (picked on the plot).")
        self.panel.set_bias(ua, lambda ok, r: self._draw())

    def use_ic(self):
        fit = getattr(self, "fit", None) or {}
        if fit.get("ic") is None or self.mode:
            return
        ua = round(fit["ic"], 2)
        self._say(f"Setting channel {self.ch} bias to the fitted Ic, {ua:.2f} µA.")
        self.panel.set_bias(ua, lambda ok, r: self._draw())

    def use_found(self):
        if self.found is None:
            return
        self.panel.set_bias(self.found, lambda ok, r: self._draw())

    # -- save ---------------------------------------------------------------------
    def save_csv(self):
        if not self.iv and not self.ic:
            self._say("No scan to save yet.", "warning")
            return
        name = time.strftime(f"snspd_ch{self.ch}_iv_%Y%m%d_%H%M%S.csv")
        path = filedialog.asksaveasfilename(parent=self.win, initialdir=savedir.initial_dir(), initialfile=name,
                                            defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        ic = dict(self.ic)
        rows = {b: [b, v, ic.get(b)] for b, v in self.iv}
        for b, c in self.ic:
            rows.setdefault(b, [b, None, c])
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([f"# SNSPD channel {self.ch}, driver {self.host}, saved {time.strftime('%Y-%m-%d %H:%M:%S')}"])
            fit = getattr(self, "fit", None) or {}
            if fit.get("ic") is not None:
                w.writerow([f"# critical current {fit['ic']:.3f} +/- {fit['err']:.3f} uA (from the {fit['how']})"])
            elif fit.get("max_bias") is not None:
                w.writerow([f"# no switch up to {fit['max_bias']:.3f} uA"])
            if self._period_ms:
                w.writerow([f"# integration {self._period_ms:g} ms per point (counts are per integration)"])
            w.writerow(["bias_uA", "monitor_V", "counts"])
            for b in sorted(rows):
                w.writerow(rows[b])
        savedir.remember(os.path.dirname(path))
        self._say(f"Saved {path}")

    # -- tab ------------------------------------------------------------------------
    def _middle_click(self, event):
        try:
            index = self.notebook.index(f"@{event.x},{event.y}")
            if self.notebook.tabs()[index] == str(self.win):
                self.close()
        except (tk.TclError, IndexError):
            pass

    def lift(self):
        if self.notebook is not None:
            try:
                self.notebook.select(self.win)
            except tk.TclError:
                pass
        else:
            self.win.lift()

    def close(self):
        if self.mode and not messagebox.askyesno("Critical current", "Stop the running scan and close?",
                                                 parent=self.win):
            return
        if self.mode:
            self._stop(self.mode)
        self._closed = True
        self._free_counter()
        self.panel.iv_tab = None
        if self.notebook is not None:
            try:
                self.notebook.unbind("<Button-2>", self._middle)
            except tk.TclError:
                pass
            try:
                self.notebook.forget(self.win)
            except tk.TclError:
                pass
        self.win.destroy()
