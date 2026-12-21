"""
SNSPD temperature chip (TQLM, Kendall 2026-12-18).

The status strip's "SNSPD T" chip shows the detector (2nd stage) temperature
from the Single Quantum driver, read every poll_s seconds (default 60) on its
own worker, so the window and the counts are not slowed down:

  hidden  at or below yellow_above_k (default 2.5 K): all is well
  yellow  above 2.5 K
  red     above red_above_k (default 5 K)
  gray ?  the driver did not give a temperature (so a silent failure is seen)

The same chip also shows "latched" in red while the scope, an image scan or
XYZ Optimization reads 0 counts (counters.check_latched, Kendall 2026-12-21),
and blinks when that starts. The latch popup still opens as before.

Nothing is blocked. When SNSPD data is started (scope Start, an image scan,
XYZ Optimization, a Santec sweep with the SNSPD) while the chip is yellow or
red, the chip blinks and a warning goes to the Log.

Profile (hardware:):
    snspd_temperature: {host: "3.3.44.57", control_port: 12000, yellow_above_k: 2.5,
                        red_above_k: 5.0, poll_s: 60}
status:
    - {key: snspd_temp, label: "SNSPD"}
"""

import logging
import time
import tkinter as tk

from qt3utils.applications.qt3microscope.widgets import GRAY, RED, ToolTip

logger = logging.getLogger(__name__)
YELLOW = "#e6c200"  # same yellow as the SuperK CLOSED state


class SnspdTemperature:
    def __init__(self, window, hub, cfg, chip):
        self.window = window
        self.hub = hub
        self.chip = chip
        self.cfg = cfg or {}
        self.host = self.cfg.get("host")  # from the profile (hardware: snspd_temperature: host:)
        if not self.host:
            raise ValueError("snspd_temperature: needs host: (the SNSPD driver's address)")
        self.port = int(self.cfg.get("control_port", 12000))
        self.limit = float(self.cfg.get("yellow_above_k", 2.5))
        self.red_limit = float(self.cfg.get("red_above_k", 5.0))
        self.poll_ms = int(1000 * max(5.0, float(self.cfg.get("poll_s", 60))))
        self.worker = hub.worker("snspd temperature")
        self.temperature = None
        self.latched = False
        self.read_at = None
        self.note = "Not read yet."
        self._blinking = False
        self._warned_at = -1e9
        self._job = None
        self._last_state = None
        self.listeners = []  # fn(temperature or None, note) after each read (the SNSPD section)
        if chip is not None:
            chip.problems_only = False  # this module decides when it shows
            self._visible(False)
            ToolTip(chip, self._tip)
            for w in chip.winfo_children():
                ToolTip(w, self._tip)
        hub.on_close(self.close)
        self._job = window.after(2000, self.poll)

    @property
    def warm(self):
        return self.temperature is not None and self.temperature > self.limit

    def set_latched(self, latched):
        """From counters.check_latched when the SNSPD latches or recovers."""
        latched = bool(latched)
        if latched == self.latched:
            return
        self.latched = latched
        self._show()
        if latched:
            self.blink()

    def _tip(self):
        latch = ("SNSPD LATCHED: it reads 0 counts (not even dark counts). Reset in the warning window, or "
                 "lower the light or the bias.\n" if self.latched else "")
        return latch + self._temp_tip()

    def _temp_tip(self):
        if self.temperature is None:
            return (f"SNSPD temperature: unknown.\n{self.note}\n"
                    f"Read every {self.poll_ms // 1000} s from the driver at {self.host}.")
        age = int(time.time() - self.read_at) if self.read_at else 0
        limit = self.red_limit if self.temperature > self.red_limit else self.limit
        state = (f"ABOVE {limit:g} K: the SNSPD may not count properly. Measurements still run."
                 if self.warm else f"At or below {self.limit:g} K.")
        return (f"SNSPD temperature {self.temperature:.2f} K, read {age} s ago ({self.note}).\n{state}\n"
                f"Read every {self.poll_ms // 1000} s from the driver at {self.host}.")

    def poll(self):
        self._job = None
        from qt3utils.hardware.singlequantum.websq_temperature import read_temperature
        self.worker.submit("read SNSPD temperature",
                           lambda: read_temperature(self.host, self.port, timeout=3.0),
                           self._read_done, quiet=True)

    def _read_done(self, ok, result):
        if ok:
            t, how = result
        else:
            t, how = None, repr(result)
        if t is not None:
            self.temperature, self.read_at, self.note = t, time.time(), how
        else:
            self.temperature, self.note = None, f"The driver did not give a temperature: {how}"
        self._show()
        for fn in self.listeners:
            try:
                fn(self.temperature, self.note)
            except Exception:
                logger.exception("SNSPD temperature listener failed")
        try:
            self._job = self.window.after(self.poll_ms, self.poll)
        except tk.TclError:
            pass

    def _show(self):
        t = self.temperature
        if t is None:
            state, color = "unknown", GRAY
        elif t > self.red_limit:
            state, color = "red", RED
        elif t > self.limit:
            state, color = "yellow", YELLOW
        else:
            state, color = "cold", None
        if self.chip is not None:
            text = None if color is None else ("T ?" if t is None else f"{t:.1f} K")
            if self.latched:  # latched wins the color; the temperature stays in the text if it is shown
                text, color = ("latched" if text is None else f"latched, {text}"), RED
            if color is not None:
                self.chip.set(text, color)
            self._visible(color is not None)
        if state != self._last_state:
            if state in ("yellow", "red"):
                limit = self.red_limit if state == "red" else self.limit
                self.hub.post("SNSPD", f"SNSPD temperature {t:.2f} K is above "
                                       f"{limit:g} K: counts may be wrong.", "warning")
            elif state == "cold" and self._last_state in ("yellow", "red"):
                self.hub.post("SNSPD", f"SNSPD temperature back to {self.temperature:.2f} K.")
            elif state == "unknown":
                logger.info("SNSPD temperature unknown: %s", self.note)
            self._last_state = state

    def _visible(self, show):
        chip = self.chip
        if chip is not None and chip.wanted != show:
            chip.wanted = show
            if chip.on_visibility:
                chip.on_visibility()

    def counting(self, what="SNSPD data"):
        """SNSPD data is starting: if warm, blink the chip and warn (never blocks)."""
        if self.latched:
            self.blink()
        if not self.warm:
            return
        now = time.monotonic()
        if now - self._warned_at < 10.0:  # a scan's start and end, or the scope resuming after it
            return
        self._warned_at = now
        limit = self.red_limit if self.temperature > self.red_limit else self.limit
        self.hub.post("SNSPD", f"{what} started with the SNSPD at {self.temperature:.2f} K "
                               f"(above {limit:g} K).", "warning")
        self.blink()

    def blink(self, times=4, ms=250):
        chip = self.chip
        if chip is None or self._blinking:
            return
        self._blinking = True
        widgets = [chip] + [w for w in chip.winfo_children()]
        normal = {w: (w.cget("bg"), w.cget("fg") if isinstance(w, tk.Label) else None) for w in widgets}
        hot = (RED if self.latched or (self.temperature is not None and self.temperature > self.red_limit)
               else YELLOW)
        text_on = "white" if hot == RED else "black"

        def step(n):
            try:
                on = n % 2 == 0 and n < 2 * times
                for w in widgets:
                    bg, fg = normal[w]
                    w.configure(bg=hot if on else bg)
                    if fg is not None:
                        w.configure(fg=text_on if on else fg)
            except tk.TclError:
                self._blinking = False
                return
            if n >= 2 * times:
                self._blinking = False
                return
            chip.after(ms, lambda: step(n + 1))

        step(0)

    def close(self):
        if self._job is not None:
            try:
                self.window.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
