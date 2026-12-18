"""
Brightness histogram under the Image scan tab's "Image settings": pixel
brightness of the shown scan on a log scale, with draggable Minimum and
Maximum bars tied to the tab's boxes. A plain Tk canvas (see BrightnessHistogram).
"""

import tkinter as tk

import numpy as np

from qt3utils.applications.qt3microscope.theme import C


class BrightnessHistogram:
    HIST_BINS = 60
    GRAB_PX = 8  # how close (screen pixels at 96 dpi) a click must be to a bar to grab it

    def __init__(self, master, row, scale, values, norm, min_entry, max_entry, visible, on_release):
        """Small histogram under "Image settings" of the pixel brightness of the
        scan shown on the left (it follows the Scan list and updates row by row
        while a scan runs). Counts are on a log scale so the few bright pixels
        still show next to the many dark ones. Two bars mark Minimum (blue) and
        Maximum (orange): drag one and its box follows, and the image takes
        the new range when you let go, as Normalize does. Typing in a box and
        pressing Enter (or Normalize) moves the bar. Under Auto the bars sit
        dashed at the darkest and brightest pixel, and the boxes show those
        values.

        Drawn on a plain Tk canvas, not matplotlib: matplotlib resizes its
        canvas for the Windows display scaling, which made the histogram
        bigger than the settings column on the 4K screen. The canvas sits in a
        holder that asks for almost no width and stretches across the column."""
        self.scale = scale
        self.values = values          # () -> the shown scan's pixel values (empty without a scan)
        self.norm = norm              # () -> (lo, hi), or (None, None) for Auto
        self.min_entry = min_entry    # () -> the Minimum box
        self.max_entry = max_entry    # () -> the Maximum box
        self.visible = visible        # () -> True while "Image settings" is open
        self.on_release = on_release  # a bar was let go: apply the boxes (Normalize)
        self._hist_drag = None   # "lo" or "hi" while a bar is dragged
        self._hist_x = {}        # "lo"/"hi" -> value where the bar is drawn
        self._hist_auto = True
        self._hist_map = None    # (x0 value, x1 value, left px, right px)
        h = int(100 * self.scale)
        holder = tk.Frame(master, width=1, height=h, bd=0, highlightthickness=0)
        holder.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(2, 2))
        holder.pack_propagate(False)
        self.hist = tk.Canvas(holder, height=h, bd=0, highlightthickness=0, bg=C.plot_bg)
        self.hist.pack(fill="both", expand=True)
        self.hist.bind("<Configure>", lambda e: self.draw())
        self.hist.bind("<ButtonPress-1>", self._hist_press)
        self.hist.bind("<B1-Motion>", self._hist_motion)
        self.hist.bind("<ButtonRelease-1>", self._hist_release)
        self.hist.bind("<Motion>", self._hist_hover)

    def _hist_bars(self, z):
        """(lo, hi, auto): where the bars go."""
        if self.norm()[0] is not None:
            return self.norm()[0], self.norm()[1], False
        if z.size:
            return float(z.min()), float(z.max()), True
        try:
            return float(self.min_entry().get()), float(self.max_entry().get()), True
        except (AttributeError, ValueError):
            return 0.0, 1.0, True

    @staticmethod
    def _fmt_value(value):
        return f"{value:.0f}" if abs(value) >= 100 else f"{value:.3g}"

    def _set_entry(self, e, value):
        if e.focus_get() is e:  # don't overwrite what is being typed
            return
        e.delete(0, "end")
        e.insert(0, self._fmt_value(value))

    @staticmethod
    def _nice_ticks(lo, hi, n=3):
        span = hi - lo
        if span <= 0:
            return [lo]
        raw = span / n
        mag = 10 ** np.floor(np.log10(raw))
        step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
        first = np.ceil(lo / step) * step
        return [float(t) for t in np.arange(first, hi + step * 1e-6, step)]

    @staticmethod
    def _eng(v):
        a = abs(v)
        if a >= 1e6:
            return f"{v / 1e6:g}M"
        if a >= 1e3:
            return f"{v / 1e3:g}k"
        return f"{v:g}"

    def _hist_px(self, v):
        x0, x1, p0, p1 = self._hist_map
        return p0 + (v - x0) / ((x1 - x0) or 1.0) * (p1 - p0)

    def _hist_value(self, px):
        x0, x1, p0, p1 = self._hist_map
        return x0 + (px - p0) / ((p1 - p0) or 1.0) * (x1 - x0)

    def draw(self):
        if self._hist_drag is not None or not self.visible():
            return
        c = self.hist
        W, H = c.winfo_width(), c.winfo_height()
        if W < 20 or H < 20:
            return
        c.delete("all")
        s = self.scale
        font = ("TkDefaultFont", 7)
        left, right, top, bottom = 4 * s, W - 6 * s, 4 * s, H - 15 * s
        c.configure(bg=C.plot_bg)
        z = np.asarray(self.values(), dtype=float)
        z = z[np.isfinite(z)]
        lo, hi, auto = self._hist_bars(z)
        self._hist_auto = auto
        if auto and z.size:
            self._set_entry(self.min_entry(), lo)
            self._set_entry(self.max_entry(), hi)
        if z.size:
            dlo, dhi = float(z.min()), float(z.max())
            if dhi <= dlo:
                dhi = dlo + 1.0
            span = (max(dhi, hi) - min(dlo, lo)) or 1.0
            x0, x1 = min(dlo, lo) - 0.03 * span, max(dhi, hi) + 0.03 * span
        else:
            span = (hi - lo) or 1.0
            x0, x1 = lo - 0.1 * span, hi + 0.1 * span
        self._hist_map = (x0, x1, left, right)
        if z.size:
            counts, edges = np.histogram(z, bins=self.HIST_BINS, range=(dlo, dhi))
            top_log = np.log10(counts.max() + 1) or 1.0
            for k, n in enumerate(counts):
                if n == 0:
                    continue
                a, b = self._hist_px(edges[k]), self._hist_px(edges[k + 1])
                y = bottom - (bottom - top) * np.log10(n + 1) / top_log
                mid = 0.5 * (edges[k] + edges[k + 1])
                color = C.plot_line if lo <= mid <= hi else C.faint
                c.create_rectangle(a, y, max(b - 0.5, a + 1), bottom, fill=color, outline="")
        else:
            c.create_text((left + right) / 2, (top + bottom) / 2, text="No scan yet", fill=C.faint, font=font)
        c.create_line(left, bottom, right, bottom, fill=C.faint)
        for t in self._nice_ticks(x0, x1):
            px = self._hist_px(t)
            if left <= px <= right:
                c.create_line(px, bottom, px, bottom + 3 * s, fill=C.faint)
                c.create_text(px, bottom + 3 * s, text=self._eng(t), anchor="n", fill=C.plot_text, font=font)
        self._hist_x = {"lo": lo, "hi": hi}
        self._draw_hist_bar("lo")
        self._draw_hist_bar("hi")

    def _draw_hist_bar(self, key):
        c = self.hist
        c.delete(key)
        H = c.winfo_height()
        px = self._hist_px(self._hist_x[key])
        dash = (4, 3) if self._hist_auto and self._hist_drag is None else ()
        c.create_line(px, 0, px, H - 15 * self.scale, fill=C.accent if key == "lo" else C.pin,
                      width=max(2, int(2 * self.scale)), dash=dash, tags=(key,))

    def _hist_near(self, x):
        """The bar within grabbing distance of x (screen px), or None."""
        if self._hist_map is None or not self._hist_x:
            return None
        d = {k: abs(self._hist_px(v) - x) for k, v in self._hist_x.items()}
        key = min(d, key=d.get)
        if d[key] > self.GRAB_PX * self.scale:
            return None
        if abs(d["lo"] - d["hi"]) < 1:  # both at the same spot: the side you clicked
            key = "hi" if x > self._hist_px(self._hist_x["lo"]) else "lo"
        return key

    def _hist_hover(self, event):
        if self._hist_drag is None:
            self.hist.configure(cursor="sb_h_double_arrow" if self._hist_near(event.x) else "")

    def _hist_press(self, event):
        key = self._hist_near(event.x)
        if key is None:
            return
        self._hist_drag = key
        self._hist_auto = False
        self._draw_hist_bar("lo")
        self._draw_hist_bar("hi")

    def _hist_motion(self, event):
        if self._hist_drag is None:
            return
        x0, x1, _, _ = self._hist_map
        v = float(np.clip(self._hist_value(event.x), min(x0, x1), max(x0, x1)))
        if self._hist_drag == "lo":
            v = max(0.0, min(v, self._hist_x["hi"]))
            entry = self.min_entry()
        else:
            v = max(v, self._hist_x["lo"])
            entry = self.max_entry()
        self._hist_x[self._hist_drag] = v
        self._draw_hist_bar(self._hist_drag)
        entry.delete(0, "end")
        entry.insert(0, self._fmt_value(v))

    def _hist_release(self, event):
        if self._hist_drag is None:
            return
        self._hist_drag = None
        self.on_release()  # applies the boxes and redraws the image and the histogram
