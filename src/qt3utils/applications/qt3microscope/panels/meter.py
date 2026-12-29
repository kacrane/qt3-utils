"""Tools > Power meter: an analog meter window for alignment.

Two needles read the same source side by side (mockups A and D, Kendall
2026-12-29):
- Coarse: a needle dial from 0 to an automatic full scale, with an orange
  mark at the peak since the last Reset peak.
- Fine: 90 % to 110 % of that peak, so a small gain or loss while you turn a
  knob shows as a large needle move. The needle pins at the ends.

The source can be any detector of Power at objective (mW) or the scope's
photon counter (the SPCM on the VQLM, the SNSPD on the TQLM, in counts/s).
The window only shows readings the panels already take (readings.py): it
never opens hardware itself. If the chosen source is not running, a button
starts it.
"""
import logging
import math
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope import statefiles
from qt3utils.applications.qt3microscope.theme import C

logger = logging.getLogger(__name__)

UPDATE_MS = 100
STALE_S = 2.0  # no new reading for this long: the needles turn gray
AVERAGES = [("Off", 0.0), ("0.3 s", 0.3), ("1 s", 1.0), ("3 s", 3.0)]
FINE_SPAN = 10.0  # fine dial: ± this many percent of the peak
OVER_FRACTION = 0.96  # coarse dial: red band from here to full scale

# Display units: (factor from the published unit, name), smallest first.
UNIT_STEPS = {
    "mW": [(1e-6, "nW"), (1e-3, "µW"), (1.0, "mW"), (1e3, "W")],
    "cts/s": [(1.0, "cts/s"), (1e3, "kcts/s"), (1e6, "Mcts/s")],
    "cts": [(1.0, "cts"), (1e3, "kcts"), (1e6, "Mcts")],
    "V": [(1e-3, "mV"), (1.0, "V")],
}


def nice_full_scale(value):
    """Smallest 1, 2 or 5 x 10^n at or above value (1 for 0 or less)."""
    if not value or value <= 0 or not math.isfinite(value):
        return 1.0
    exp = math.floor(math.log10(value))
    for m in (1.0, 2.0, 5.0, 10.0):
        fs = m * 10 ** exp
        if fs >= value * (1 - 1e-9):
            return fs
    return 10 ** (exp + 1)


def display_unit(unit, full_scale):
    """(factor, name) to show values of this size in, e.g. 0.004 mW -> µW."""
    steps = UNIT_STEPS.get(unit)
    if not steps:
        return 1.0, unit
    best = steps[0]
    for factor, name in steps:
        if full_scale >= factor * (1 - 1e-9):
            best = (factor, name)
    return best


def major_ticks(full_scale_display):
    """Labeled tick values from 0 to the full scale (display units)."""
    lead = full_scale_display / 10 ** math.floor(math.log10(full_scale_display))
    n = {1: 5, 2: 4, 5: 5}.get(int(round(lead)), 5)
    step = full_scale_display / n
    return [i * step for i in range(n + 1)], 5 if n == 4 else 4  # minor ticks between labels


def tick_text(v):
    if v == 0:
        return "0"
    if abs(v) >= 100 or float(v).is_integer():
        return f"{v:.0f}"
    if abs(v) >= 10:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{v:.2f}".rstrip("0").rstrip(".")


def value_text(value, factor, unit_name):
    if value is None or not math.isfinite(value):
        return "—"
    v = value / factor
    if abs(v) >= 100:
        s = f"{v:.1f}"
    elif abs(v) >= 10:
        s = f"{v:.2f}"
    else:
        s = f"{v:.3f}"
    return f"{s} {unit_name}"


class MeterWindow:
    def __init__(self, master, readings, setup="", scale=1.0, on_close=None):
        self.readings = readings
        self.scale = scale
        self.on_close = on_close
        self.state_file = f"qt3microscope_meter_{setup}.json"
        saved = statefiles.load(self.state_file)
        self.peak = None
        self.full_scale = None
        self._job = None
        self._closed = False

        self.win = tk.Toplevel(master)
        self.win.title("Power meter")
        self.win.configure(bg=C.bg)
        self.win.minsize(self.px(560), self.px(330))
        if saved.get("geometry"):
            try:
                self.win.geometry(saved["geometry"])
            except tk.TclError:
                pass
        else:
            self.win.geometry(f"{self.px(760)}x{self.px(400)}")
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        self.source_var = tk.StringVar()
        self.avg_var = tk.StringVar(value=saved.get("average", "0.3 s"))
        self.top_var = tk.BooleanVar(value=bool(saved.get("on_top", False)))
        self._build()
        self._fill_sources(saved.get("source"))
        self._set_on_top()
        self._tick()

    def px(self, v):
        return int(round(v * self.scale))

    # -- layout -----------------------------------------------------------------
    def _build(self):
        top = ttk.Frame(self.win, padding=(8, 6, 8, 2))
        top.pack(side="top", fill="x")
        ttk.Label(top, text="Source").pack(side="left")
        self.source_box = ttk.Combobox(top, textvariable=self.source_var, state="readonly", width=28)
        self.source_box.pack(side="left", padx=(4, 14))
        self.source_box.bind("<<ComboboxSelected>>", lambda e: self._source_changed())
        ttk.Label(top, text="Average").pack(side="left")
        avg = ttk.Combobox(top, textvariable=self.avg_var, state="readonly", width=6,
                           values=[a for a, _ in AVERAGES])
        avg.pack(side="left", padx=(4, 14))
        avg.bind("<<ComboboxSelected>>", lambda e: self._save())
        ttk.Checkbutton(top, text="Keep on top", variable=self.top_var,
                        command=self._set_on_top).pack(side="left")
        ttk.Button(top, text="Reset peak", command=self.reset_peak).pack(side="right")

        # Shown when the source isn't giving readings: what to do about it.
        self.status = ttk.Frame(self.win, padding=(8, 0))
        self.status_lbl = ttk.Label(self.status, text="", foreground=C.orange)
        self.status_lbl.pack(side="left")
        self.start_btn = ttk.Button(self.status, text="Start", command=self._start_source)

        body = ttk.Frame(self.win, padding=(8, 4, 8, 8))
        body.pack(side="top", fill="both", expand=True)
        body.columnconfigure(0, weight=1, uniform="dial")
        body.columnconfigure(1, weight=1, uniform="dial")
        body.rowconfigure(0, weight=1)
        self.body = body
        coarse = ttk.LabelFrame(body, text="Coarse", padding=4)
        coarse.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        fine = ttk.LabelFrame(body, text=f"Fine (±{FINE_SPAN:.0f}% of peak)", padding=4)
        fine.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        kw = dict(bg=C.plot_bg, highlightthickness=1, highlightbackground=C.border)
        self.coarse = tk.Canvas(coarse, width=self.px(340), height=self.px(230), **kw)
        self.coarse.pack(fill="both", expand=True)
        self.fine = tk.Canvas(fine, width=self.px(340), height=self.px(230), **kw)
        self.fine.pack(fill="both", expand=True)
        self.peak_lbl = ttk.Label(coarse, text="", foreground=C.muted)
        self.peak_lbl.pack(anchor="w", pady=(4, 0))
        ttk.Label(fine, text="needle pins at the ends", foreground=C.muted).pack(anchor="w", pady=(4, 0))
        for cv in (self.coarse, self.fine):
            cv.bind("<Configure>", lambda e: self._draw())

    def _fill_sources(self, wanted=None):
        sources = self.readings.ordered()
        self._labels = {s.label: s.key for s in sources}
        self.source_box.configure(values=list(self._labels))
        keys = [s.key for s in sources]
        current = self._labels.get(self.source_var.get())
        key = current if current in keys else wanted if wanted in keys else (keys[0] if keys else None)
        src = self.readings.get(key) if key else None
        self.source_var.set(src.label if src else "")
        self.key = key
        self._update_title()

    def _source_changed(self):
        self.key = self._labels.get(self.source_var.get())
        self.reset_peak()
        self._update_title()
        self._save()

    def _update_title(self):
        src = self.readings.get(self.key) if self.key else None
        self.win.title(f"Power meter — {src.label}" if src else "Power meter")

    def _set_on_top(self):
        try:
            self.win.attributes("-topmost", bool(self.top_var.get()))
        except tk.TclError:
            pass
        self._save()

    def reset_peak(self):
        self.peak = None
        self.full_scale = None
        self._draw()

    def _start_source(self):
        src = self.readings.get(self.key) if self.key else None
        if src is not None and src.start is not None:
            try:
                src.start()
            except Exception:
                logger.exception("meter: could not start %s", src.label)

    def lift(self):
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass

    # -- updates -----------------------------------------------------------------
    def _avg_s(self):
        return dict(AVERAGES).get(self.avg_var.get(), 0.0)

    def _tick(self):
        if self._closed:
            return
        # Sources a panel declared after the window opened (or a renamed scope signal).
        if set(self._labels) != {s.label for s in self.readings.ordered()}:
            self._fill_sources()
        self._draw()
        self._job = self.win.after(UPDATE_MS, self._tick)

    def _current(self):
        """(source, averaged value, fresh?)."""
        src = self.readings.get(self.key) if self.key else None
        if src is None:
            return None, None, False
        value = src.average(self._avg_s())
        age = src.age()
        fresh = value is not None and age is not None and age < STALE_S and not src.note
        return src, value, fresh

    def _show_status(self, src, fresh):
        text, show_start = "", False
        if src is None:
            text = "No sources: Power at objective or the scope did not start."
        elif src.note:
            text = f"{src.label}: {src.note}"
        elif not fresh:
            running = src.running() if src.running is not None else True
            if not running and src.start is not None:
                text, show_start = f"{src.label}: not taking readings.", True
            else:
                text = f"Waiting for readings from {src.label}…"
        if text:
            self.status_lbl.configure(text=text)
            if show_start:
                self.start_btn.configure(text="Start the scope" if src.key == "scope" else "Start power readings")
                self.start_btn.pack(side="left", padx=8)
            else:
                self.start_btn.pack_forget()
            if not self.status.winfo_ismapped():
                self.status.pack(side="top", fill="x", before=self.body)
        elif self.status.winfo_ismapped():
            self.status.pack_forget()

    def _draw(self):
        if self._closed:
            return
        src, value, fresh = self._current()
        self._show_status(src, fresh)
        if fresh and value is not None and math.isfinite(value):
            if self.peak is None or value > self.peak:
                self.peak = value
        top = max(v for v in (self.peak, value if fresh else None, 0.0) if v is not None)
        if self.full_scale is None or top > self.full_scale:
            self.full_scale = nice_full_scale(top)
        unit = src.unit if src else ""
        factor, unit_name = display_unit(unit, self.full_scale)
        label = src.label if src else ""
        self._draw_coarse(label, value, fresh, factor, unit_name)
        self._draw_fine(label, value, fresh, factor, unit_name)
        self.peak_lbl.configure(text="orange = peak " + value_text(self.peak, factor, unit_name)
                                if self.peak is not None else "orange = peak (none yet)")

    def _draw_coarse(self, label, value, fresh, factor, unit_name):
        cv = self.coarse
        cv.delete("all")
        w, h = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        pad = self.px(12)
        r = min((w - 2 * pad) / 2 - self.px(14), h - self.px(92))
        r = max(r, self.px(40))
        cx, cy = w / 2, pad + self.px(22) + r + self.px(6)
        fg, muted = C.plot_text, C.faint
        cv.create_text(pad, pad, text=label, anchor="nw", fill=muted, font=("TkDefaultFont", 9))

        def pt(frac, rad):
            a = math.radians(180 - 180 * frac)
            return cx + rad * math.cos(a), cy - rad * math.sin(a)

        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=0, extent=180, style="arc",
                      outline=fg, width=2)
        # Over-range band at the top end.
        rb = r - self.px(4)
        cv.create_arc(cx - rb, cy - rb, cx + rb, cy + rb, start=0, extent=180 * (1 - OVER_FRACTION),
                      style="arc", outline=C.red, width=self.px(7))
        fs_disp = self.full_scale / factor
        majors, minors = major_ticks(fs_disp)
        n_major = len(majors) - 1
        for i in range(n_major * minors + 1):
            frac = i / (n_major * minors)
            major = i % minors == 0
            x0, y0 = pt(frac, r)
            x1, y1 = pt(frac, r - self.px(14 if major else 7))
            cv.create_line(x0, y0, x1, y1, fill=fg, width=2 if major else 1)
        for i, v in enumerate(majors):
            x, y = pt(i / n_major, r - self.px(30))
            cv.create_text(x, y, text=tick_text(v), fill=fg, font=("TkDefaultFont", 10))
        cv.create_text(cx, cy - r * 0.42, text=unit_name, fill=muted, font=("TkDefaultFont", 10))
        if self.peak is not None and self.peak > 0:
            frac = min(1.0, self.peak / self.full_scale)
            x0, y0 = pt(frac, r - self.px(2))
            x1, y1 = pt(frac, r - self.px(18))
            cv.create_line(x0, y0, x1, y1, fill=C.orange, width=self.px(4))
        if value is not None and math.isfinite(value):
            frac = min(1.02, max(-0.02, value / self.full_scale))
            x, y = pt(frac, r - self.px(8))
            cv.create_line(cx, cy, x, y, fill=C.red if fresh else muted, width=self.px(3))
        dot = self.px(7)
        cv.create_oval(cx - dot, cy - dot, cx + dot, cy + dot, fill=fg, outline="")
        cv.create_text(cx, cy + self.px(12), text=value_text(value, factor, unit_name), anchor="n",
                       fill=fg if fresh else muted, font=("TkDefaultFont", 20, "bold"))

    def _draw_fine(self, label, value, fresh, factor, unit_name):
        cv = self.fine
        cv.delete("all")
        w, h = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        pad = self.px(12)
        fg, muted = C.plot_text, C.faint
        cv.create_text(pad, pad, text=label, anchor="nw", fill=muted, font=("TkDefaultFont", 9))
        pct = None
        if value is not None and self.peak and self.peak > 0 and math.isfinite(value):
            pct = 100.0 * value / self.peak
        head = value_text(value, factor, unit_name)
        if pct is not None:
            head += f"  ({pct - 100:+.1f}%)"
        cv.create_text(w / 2, pad + self.px(20), text=head, anchor="n",
                       fill=fg if fresh else muted, font=("TkDefaultFont", 15, "bold"))
        # A wide, shallow arc: the pivot sits well below it.
        half = 40.0  # degrees either side of straight up
        top_y = pad + self.px(64)
        r = min((w - 2 * pad - self.px(30)) / (2 * math.sin(math.radians(half))),
                (h - top_y - pad) / (1 - math.cos(math.radians(half))) if h - top_y - pad > 0 else 1e9)
        r = max(r, self.px(60))
        cx, cy = w / 2, top_y + r + self.px(20)

        def pt(p, rad):  # p in percent of peak
            a = math.radians(90 + half * (100.0 - p) / FINE_SPAN)
            return cx + rad * math.cos(a), cy - rad * math.sin(a)

        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=90 - half, extent=2 * half,
                      style="arc", outline=fg, width=2)
        lo, hi = 100 - FINE_SPAN, 100 + FINE_SPAN
        p = lo
        while p <= hi + 1e-9:
            major = abs((p - 100) % 5) < 1e-6 or abs((p - 100) % 5 - 5) < 1e-6
            x0, y0 = pt(p, r)
            x1, y1 = pt(p, r - self.px(14 if major else 7))
            cv.create_line(x0, y0, x1, y1, fill=fg, width=2 if major else 1)
            if major:
                x, y = pt(p, r + self.px(14))
                cv.create_text(x, y, text="peak" if abs(p - 100) < 1e-6 else f"{p:.0f}%",
                               fill=fg, font=("TkDefaultFont", 10))
            p += 1.0
        if pct is not None:
            p = min(hi + 0.4, max(lo - 0.4, pct))  # pins just past the ends
            x0, y0 = pt(p, r + self.px(4))
            # From the bottom of the dial up through the scale (the pivot is below the window).
            x1, y1 = pt(p, r - max(self.px(40), h - pad - top_y))
            cv.create_line(x1, y1, x0, y0, fill=C.red if fresh else muted, width=self.px(3))
        elif self.peak is None:
            cv.create_text(w / 2, top_y + self.px(60), text="no peak yet", fill=muted,
                           font=("TkDefaultFont", 10))

    # -- closing -----------------------------------------------------------------
    def _save(self):
        try:
            geo = self.win.geometry()
        except tk.TclError:
            geo = None
        statefiles.update(self.state_file, {"source": getattr(self, "key", None), "average": self.avg_var.get(),
                                            "on_top": bool(self.top_var.get()), "geometry": geo},
                          what="power meter settings")

    def close(self):
        if self._closed:
            return
        self._save()
        self._closed = True
        if self._job is not None:
            try:
                self.win.after_cancel(self._job)
            except tk.TclError:
                pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        if self.on_close is not None:
            self.on_close()
