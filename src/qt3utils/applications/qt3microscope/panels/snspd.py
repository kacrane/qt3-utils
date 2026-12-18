"""
SNSPD drawer section (TQLM, Kendall 2026-12-18).

For the channel the scope counts (scope_channel): its bias current, which can
be typed or changed with the arrows in 0.05 µA steps (sent to the driver when
you press Enter, leave the box, or stop clicking the arrows for a moment),
its trigger level, whether the detectors are on, and the temperature (from
the SNSPD T chip's reader). "Critical current check…" opens a tab like the
driver's IV curve page for that channel (panels/snspd_iv.py).

The values are read again every poll_s seconds (default 60) and after each
change, on the section's own worker.

Profile (hardware:):
    snspd: {host: "3.3.44.57", control_port: 12000, poll_s: 60, scope_channel: 1,
            bias_step_ua: 0.05, bias_max_ua: 100}
"""

import logging
import time
import tkinter as tk
from tkinter import ttk

from qt3utils.applications.qt3microscope.widgets import GRAY, GREEN, RED, ToolTip
from qt3utils.applications.qt3microscope.theme import C

logger = logging.getLogger(__name__)

REQUESTS = ("NumberOfDetectors", "BiasCurrent", "TriggerLevel", "DetectorEnable", "SoftwareVersion")
SEND_AFTER_MS = 700  # arrows: send once the clicking stops this long


def read_driver(host, port, timeout=3.0):
    """{label: value} for the values the driver answers (2026-12-17 probe)."""
    from qt3utils.hardware.singlequantum.websq_bias import request
    values = {}
    for name in REQUESTS:
        try:
            v = request(host, port, name, timeout=timeout)
        except OSError:
            if not values:
                raise  # the driver is not there at all
            continue
        if v is not None:
            values[name] = v
    return values


class SnspdPanel:
    def __init__(self, section, hub, cfg, set_status=None, scale=1.0):
        self.section = section
        self.hub = hub
        self.cfg = cfg or {}
        self.host = self.cfg.get("host")
        if not self.host:
            raise ValueError("snspd: needs host: (the SNSPD driver's address)")
        self.port = int(self.cfg.get("control_port", 12000))
        self.poll_ms = int(1000 * max(5.0, float(self.cfg.get("poll_s", 60))))
        self.channel = int(self.cfg.get("scope_channel", 1))
        self.step = float(self.cfg.get("bias_step_ua", 0.05))
        self.bias_max = float(self.cfg.get("bias_max_ua", 100.0))
        self.scale = scale
        self.set_status = set_status
        self.worker = hub.worker("snspd control")
        self.values = {}
        self.read_at = None
        self.error = None
        self.temperature = None
        self.scope = None          # the scope panel (set by the window): the IV check needs it stopped
        self.iv_tab = None
        self._job = None
        self._send_job = None
        self._busy = False
        self._editing = False
        self._build(section.body)
        hub.on_close(self.close)
        self._job = section.after(1500, self.read_now)

    # -- layout -----------------------------------------------------------------
    def _build(self, body):
        top = ttk.Frame(body)
        top.pack(fill="x")
        self.temp_var = tk.StringVar(value="Temperature: —")
        ttk.Label(top, textvariable=self.temp_var, font=("TkDefaultFont", 10, "bold")).pack(side="left")
        self.read_btn = ttk.Button(top, text="Read now", command=self.read_now)
        self.read_btn.pack(side="right")
        ToolTip(self.read_btn, "Read the bias current and trigger level from the driver again.")

        row = ttk.Frame(body)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text=f"Ch {self.channel} bias (µA)").pack(side="left")
        self.bias_var = tk.StringVar(value="")
        self.bias_box = ttk.Spinbox(row, from_=0.0, to=self.bias_max, increment=self.step, format="%.2f",
                                    width=8, textvariable=self.bias_var, command=self._arrow)
        self.bias_box.pack(side="left", padx=(6, 0))
        self.bias_box.bind("<Return>", lambda e: self._send_now())
        self.bias_box.bind("<KP_Enter>", lambda e: self._send_now())
        self.bias_box.bind("<FocusOut>", lambda e: self._send_now() if self._editing else None)
        self.bias_box.bind("<Key>", self._typed, add="+")
        ToolTip(self.bias_box, f"Bias current of channel {self.channel} (the scope's). Type a value and press "
                               f"Enter, or click the arrows ({self.step:g} µA a click). It is sent to the driver "
                               f"once you stop clicking.")
        self.bias_state = ttk.Label(row, text="", foreground=C.faint)
        self.bias_state.pack(side="left", padx=(6, 0))

        self.info_var = tk.StringVar(value="Not read yet.")
        self.info = ttk.Label(body, textvariable=self.info_var, foreground=C.faint,
                              wraplength=int(340 * self.scale), justify="left")
        self.info.pack(anchor="w", pady=(4, 0))

        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(6, 0))
        self.iv_btn = ttk.Button(btns, text="Critical current check…", command=self.open_iv)
        self.iv_btn.pack(side="left")
        ToolTip(self.iv_btn, f"Open a tab with the driver's IV scan and bias finder for channel {self.channel}.")

    # -- bias box ---------------------------------------------------------------
    def _typed(self, event):
        if event.keysym in ("Up", "Down"):
            self._arrow()  # arrow keys step the Spinbox too
            return
        if event.keysym not in ("Return", "KP_Enter", "Tab"):
            self._editing = True
            self.bias_state.configure(text="Enter sends", foreground=C.faint)

    def _arrow(self):
        self._editing = True
        self.bias_state.configure(text="…", foreground=C.faint)
        if self._send_job is not None:
            self.section.after_cancel(self._send_job)
        self._send_job = self.section.after(SEND_AFTER_MS, self._send_now)

    def _send_now(self):
        if self._send_job is not None:
            try:
                self.section.after_cancel(self._send_job)
            except tk.TclError:
                pass
            self._send_job = None
        try:
            ua = round(float(self.bias_var.get()), 3)
        except ValueError:
            self.bias_state.configure(text="not a number", foreground=C.red)
            return
        if not 0.0 <= ua <= self.bias_max:
            self.bias_state.configure(text=f"0 to {self.bias_max:g} µA", foreground=C.red)
            return
        if self.bias is not None and abs(ua - self.bias) < 0.0005:
            self._editing = False
            self.bias_state.configure(text="")
            return
        self.set_bias(ua)

    def set_bias(self, ua, on_done=None):
        """Send a bias for the scope channel (also used by the IV tab and the latch warning)."""
        from qt3utils.hardware.singlequantum.websq_bias import set_bias
        self.bias_state.configure(text="sending…", foreground=C.faint)
        ch = self.channel

        def done(ok, result):
            self._editing = False
            if ok and isinstance(result, list) and len(result) >= ch:
                self.values["BiasCurrent"] = result
                got = float(result[ch - 1])
                if abs(got - ua) <= 0.005:
                    self.bias_state.configure(text="set", foreground=C.green)
                    self.hub.post("SNSPD", f"Channel {ch} bias set to {got:.2f} µA.")
                else:
                    self.bias_state.configure(text=f"driver kept {got:.2f}", foreground=C.red)
                    self.hub.post("SNSPD", f"Channel {ch} bias: asked {ua:.2f} µA, the driver has {got:.2f} µA.",
                                  "warning")
                self.read_at, self.error = time.time(), None
                self._show()
            else:
                self.bias_state.configure(text="not sent", foreground=C.red)
                self.hub.post("SNSPD", f"Could not set the channel {ch} bias: {result!r}", "warning")
            if on_done:
                on_done(ok, result)
        self.worker.submit(f"set SNSPD ch{ch} bias {ua:.2f}", lambda: set_bias(self.host, self.port, ch, ua), done)

    @property
    def bias(self):
        b = self.values.get("BiasCurrent")
        try:
            return float(b[self.channel - 1])
        except (TypeError, IndexError, ValueError):
            return None

    # -- reading ----------------------------------------------------------------
    def read_now(self):
        if self._job is not None:
            try:
                self.section.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        if self._busy:
            return
        self._busy = True
        self.read_btn.configure(state="disabled")
        self.worker.submit("read SNSPD settings", lambda: read_driver(self.host, self.port),
                           self._read_done, quiet=True)

    def _read_done(self, ok, result):
        self._busy = False
        try:
            self.read_btn.configure(state="normal")
        except tk.TclError:
            return
        if ok and result:
            self.values, self.read_at, self.error = result, time.time(), None
        else:
            self.error = repr(result) if not ok else "the driver gave no values"
            logger.info("SNSPD settings not read: %s", self.error)
        self._show()
        try:
            self._job = self.section.after(self.poll_ms, self.read_now)
        except tk.TclError:
            pass

    def show_temperature(self, t, note=""):
        """Called by the SNSPD T chip's reader after each read."""
        self.temperature = t
        self.temp_var.set("Temperature: ?" if t is None else f"Temperature: {t:.2f} K")
        self._summary()

    def _show(self):
        v = self.values
        b = self.bias
        if b is not None and not self._editing and self._send_job is None:
            self.bias_var.set(f"{b:.2f}")
        trig = v.get("TriggerLevel")
        try:
            trig = f"{float(trig[self.channel - 1]):.0f} mV"
        except (TypeError, IndexError, ValueError):
            trig = "—"
        enabled = v.get("DetectorEnable")
        when = time.strftime("%H:%M:%S", time.localtime(self.read_at)) if self.read_at else "never"
        parts = [f"Trigger level {trig}"]
        if enabled is not None:
            parts.append("detectors ON" if enabled else "detectors OFF")
        if v.get("SoftwareVersion"):
            parts.append(f"driver {v['SoftwareVersion']}")
        parts.append(f"read {when}")
        if self.error:
            parts.append(f"last read failed: {self.error}")
        self.info_var.set(", ".join(parts))
        self.info.configure(foreground=C.red if self.error or enabled is False else C.faint)
        self._summary()

    def _summary(self):
        v = self.values
        bits = []
        if self.temperature is not None:
            bits.append(f"{self.temperature:.2f} K")
        if self.bias is not None:
            bits.append(f"ch{self.channel} {self.bias:.2f} µA")
        if v.get("DetectorEnable") is False:
            bits.append("detectors OFF")
        if self.error and not v:
            bits.append("not connected")
        self.section.set_summary(", ".join(bits) or "—")
        if self.set_status:
            if self.error and not v:
                self.set_status("not connected", GRAY)
            elif v.get("DetectorEnable") is False:
                self.set_status("detectors OFF", RED)
            else:
                self.set_status(", ".join(bits) or "—", GREEN)

    # -- latching ---------------------------------------------------------------
    def reset_latch(self, on_done=None):
        """Bias to 0 and back, which brings a latched SNSPD back to counting."""
        ua = self.bias
        if ua is None or ua <= 0:
            self.hub.post("SNSPD", "Reset: the bias current is not known yet.", "warning")
            return
        self.hub.post("SNSPD", f"Resetting channel {self.channel}: bias to 0, then back to {ua:.2f} µA.")
        self.set_bias(0.0, lambda ok, r: self.section.after(300, lambda: self.set_bias(ua, on_done)) if ok
                      else (on_done and on_done(ok, r)))

    # -- IV tab -------------------------------------------------------------------
    def open_iv(self):
        if self.iv_tab is not None:
            self.iv_tab.lift()
            return
        from qt3utils.applications.qt3microscope.panels.snspd_iv import CriticalCurrentTab
        self.iv_tab = CriticalCurrentTab(self)

    def close(self):
        for job in (self._job, self._send_job):
            if job is not None:
                try:
                    self.section.after_cancel(job)
                except tk.TclError:
                    pass
        self._job = self._send_job = None
