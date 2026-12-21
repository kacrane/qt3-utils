"""
Photon counter for the scope strip and the scans, chosen by the profile.

VQLM: an SPCM on an NI DAQ counter. The profile's scope section gives the
DAQ fields directly (daq_name, signal_terminal, signal_counter, ...).

TQLM: the Single Quantum SNSPD over Ethernet. The scope section has a
counter entry naming the class, as qt3scope's YAML files do:

    scope:
      detector: SNSPD
      counter:
        import_path: qt3utils.hardware.singlequantum.websq_timed_counter
        class_name: WebSqTimedCounter
        configure: {host: "3.3.44.57", counts_port: 12345, ...}

Both kinds have the same methods (start, stop, configure_sample_time,
sample_batch_counts), so the scope and the scans don't care which it is.
"""

import importlib
import logging


def counter_spec(cfg):
    """The counter entry of a scope section, or None for the NI DAQ fields."""
    spec = (cfg or {}).get("counter")
    return spec if isinstance(spec, dict) and spec.get("class_name") else None


def is_daq_counter(cfg):
    return counter_spec(cfg) is None


def make_counter(cfg, sample_time):
    """Build the counter the scope section describes (call on its worker)."""
    spec = counter_spec(cfg)
    if spec is not None:
        mod = importlib.import_module(spec["import_path"])
        counter = getattr(mod, spec["class_name"])()
        counter.configure(dict(spec.get("configure") or {}))
        counter.configure_sample_time(sample_time=sample_time)
        return counter
    from qt3utils.hardware.nidaq.counters.nidaqtimedratecounter import NidaqTimedRateCounter
    c = cfg or {}
    return NidaqTimedRateCounter(
        daq_name=c.get("daq_name", "Dev1"), signal_terminal=c.get("signal_terminal", "PFI0"),
        clock_rate=int(c.get("clock_rate", 100000)), sample_time_in_seconds=sample_time,
        clock_terminal=(c.get("clock_terminal") or None),
        read_write_timeout=float(c.get("read_write_timeout", 10)),
        signal_counter=c.get("signal_counter", "ctr2"))


def detector_name(cfg):
    return (cfg or {}).get("detector") or ("SPCM" if is_daq_counter(cfg) else "Counter")


def source_text(cfg):
    """Where the counts come from, for the scope's status line."""
    spec = counter_spec(cfg)
    if spec is not None:
        conf = spec.get("configure") or {}
        where = conf.get("host")
        if where and conf.get("counts_port"):
            where = f"{where}:{conf['counts_port']}"
        return where or spec["class_name"]
    c = cfg or {}
    return f"{c.get('daq_name', 'Dev1')}/{c.get('signal_terminal', 'PFI0')} ({c.get('signal_counter', 'ctr2')})"


_warning = {"win": None}  # the open "no counts" window, if any


def _has_counts(values):
    import numpy as np
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    return v.size > 0 and bool(np.any(v != 0))


def warn_if_no_counts(widget, values, cfg, what="scan"):
    """A first read of exactly 0 counts almost always means the detector is
    off (Kendall, 2026-11-09). Opens a warning window (the measurement keeps
    running) and logs it; clear_no_counts_warning() closes the window once
    counts come in. Returns True when it warned. Only for profiles whose
    scope section sets warn_zero_counts: true (the VQLM SPCM)."""
    if not (cfg or {}).get("warn_zero_counts", False):
        return False
    try:
        import numpy as np
        v = np.asarray(values, dtype=float)
        if v[np.isfinite(v)].size == 0 or _has_counts(values):
            return False
    except Exception:
        return False
    name = detector_name(cfg)
    text = (f"The {name} read 0 counts at the start of this {what}. Check that the {name} is "
            f"switched on, and that the flip mirrors send the light to it.")
    print(f"WARNING: {text}")
    widget.after(10, lambda: _show(widget, f"No counts from the {name}", text))  # not inside the data callback
    return True


def _show(widget, title, text):
    import tkinter as tk
    from tkinter import ttk
    win = _warning["win"]
    try:
        if win is not None and win.winfo_exists():
            win.msg.configure(text=text)
            win.lift()
            return
    except tk.TclError:
        pass
    try:
        top = widget.winfo_toplevel()
        win = tk.Toplevel(top)
        win.title(title)
        win.transient(top)
        win.resizable(False, False)
        scale = max(1.0, win.winfo_fpixels("1i") / 96.0)
        body = ttk.Frame(win, padding=int(14 * scale))
        body.pack(fill="both", expand=True)
        win.msg = ttk.Label(body, text=text, wraplength=int(360 * scale), justify="left")
        win.msg.pack(anchor="w")
        ttk.Label(body, text="This closes by itself once counts come in.",
                  wraplength=int(360 * scale), justify="left").pack(anchor="w", pady=(int(6 * scale), 0))
        ttk.Button(body, text="OK", command=win.destroy).pack(anchor="e", pady=(int(10 * scale), 0))
        win.update_idletasks()
        x = top.winfo_rootx() + (top.winfo_width() - win.winfo_reqwidth()) // 2
        y = top.winfo_rooty() + (top.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        _warning["win"] = win
    except tk.TclError:
        pass


def clear_no_counts_warning(values):
    """Close the "no counts" window once a read is not all zeros."""
    win = _warning["win"]
    if win is None:
        return
    try:
        if not _has_counts(values):
            return
    except Exception:
        return
    _warning["win"] = None
    try:
        win.destroy()
        print("Counts are coming in again; the no-counts warning closed.")
    except Exception:
        pass


# ----- SNSPD latching (TQLM, Kendall 2026-12-18) ------------------------------
# A latched SNSPD stays in its normal (resistive) state and stops clicking, so
# it reads exactly 0 even in the dark (it reads ~2 counts/ms dark when it
# works). Like the VQLM "is the SPCM on?" check, a warning window opens (the
# measurement keeps running) and closes by itself once counts come back. Its
# Reset button sets the bias to 0 and back (set by the window: latch_reset).
# Only for profiles whose scope section sets warn_latched: true.
LATCH_ZEROS = 3          # this many 0 reads in a row mean latched
# A latched SNSPD can give short bursts of counts (~0.1 s about once a second,
# TQLM 2026-12-21) and latch again, so the warning closes only after this
# many reads in a row with counts, not at the first one.
LATCH_CLEAR = 20
_latch = {"win": None, "zeros": 0, "live": 0, "latched": False, "dismissed": False}
latch_reset = {"fn": None}   # fn(on_done) that cycles the bias, or None
latch_open_iv = {"fn": None}  # fn() that opens the Critical current tab (set by the window)
latch_listeners = []         # fn(latched: bool), called when the state changes (the SNSPD chip)


def _notify_latch(state):
    for fn in list(latch_listeners):
        try:
            fn(state)
        except Exception:
            logging.getLogger(__name__).exception("latch listener failed")


def check_latched(widget, values, cfg, what="scan", go_to=None):
    """Look at a read (counts per sample/pixel, oldest first). Opens the
    latch warning after LATCH_ZEROS reads of 0 in a row and closes it after
    LATCH_CLEAR reads with counts in a row. Returns True while latched.

    go_to (image scans only, Kendall 2026-12-21): fn(report) that moves the
    piezos to where the counts dropped to 0; with it the window also offers
    the Critical current tab, so a bias can be chosen at the bright spot.
    report(text) shows a note in the window."""
    if not (cfg or {}).get("warn_latched", False):
        return False
    try:
        import numpy as np
        v = np.asarray(values, dtype=float).ravel()
        v = v[np.isfinite(v)]
    except Exception:
        return False
    was = _latch["latched"]
    for x in v:
        if x == 0:
            _latch["zeros"] += 1
            _latch["live"] = 0
            if _latch["zeros"] >= LATCH_ZEROS:
                _latch["latched"] = True
        else:
            _latch["live"] += 1
            _latch["zeros"] = 0
            if _latch["latched"] and _latch["live"] >= LATCH_CLEAR:
                _latch["latched"] = False
    if _latch["latched"] != was:
        _notify_latch(_latch["latched"])
    if not _latch["latched"]:
        if _latch["win"] is not None or _latch["dismissed"]:
            _latch["dismissed"] = False
            _close_latch()
        return False
    if _latch["win"] is None and not _latch["dismissed"]:
        name = detector_name(cfg)
        text = (f"The {name} reads 0 counts during this {what}, not even dark counts. It has probably "
                f"latched (switched to its normal state and stopped counting), for example after too much "
                f"light or a bias current too close to the critical current. The {what} keeps running, "
                f"but its counts are 0.\n\nReset sets the bias current to 0 and back. If it latches "
                f"again, lower the light or the bias (SNSPD section).")
        if go_to is not None:
            text = (f"The {name} reads 0 counts during this {what}, not even dark counts. It has probably "
                    f"latched on a spot brighter than where the bias was chosen. The {what} keeps running, "
                    f"but its counts are 0.\n\nTo choose a new bias: pause or cancel the scan, Go to latch "
                    f"point (where the counts dropped to 0), run a Critical current check there and set a "
                    f"bias in the green range. Reset only sets the bias to 0 and back, so over the same "
                    f"bright spot it will latch again.")
        print(f"WARNING: {text}")
        logging.getLogger(__name__).warning("%s latched? The %s reads 0 counts.", name, what)
        _latch["win"] = "opening"
        widget.after(10, lambda: _show_latch(widget, f"{name} latched?", text, go_to))
    return True


def _close_latch():
    win = _latch["win"]
    _latch["win"] = None
    if win is None or win == "opening":
        return
    try:
        win.destroy()
        print("SNSPD counts are back; the latch warning closed.")
    except Exception:
        pass


def _show_latch(widget, title, text, go_to=None):
    import tkinter as tk
    from tkinter import ttk
    if _latch["win"] != "opening":
        return  # counts came back before the window opened
    try:
        top = widget.winfo_toplevel()
        win = tk.Toplevel(top)
        win.title(title)
        win.transient(top)
        win.resizable(False, False)
        scale = max(1.0, win.winfo_fpixels("1i") / 96.0)
        body = ttk.Frame(win, padding=int(14 * scale))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=text, wraplength=int(380 * scale), justify="left").pack(anchor="w")
        ttk.Label(body, text="This closes by itself once counts come in.",
                  wraplength=int(380 * scale), justify="left").pack(anchor="w", pady=(int(6 * scale), 0))
        row = ttk.Frame(body)
        row.pack(anchor="e", pady=(int(10 * scale), 0))
        note = ttk.Label(body, text="", wraplength=int(380 * scale), justify="left")
        note.pack(anchor="w", pady=(int(6 * scale), 0), before=row)

        def report(t):
            try:
                note.configure(text=t)
            except tk.TclError:
                pass
        if go_to is not None:
            tools = ttk.Frame(body)
            tools.pack(anchor="w", pady=(int(8 * scale), 0), before=note)
            ttk.Button(tools, text="Go to latch position", command=lambda: go_to(report)).pack(
                side="left", padx=(0, int(6 * scale)))
            if latch_open_iv["fn"] is not None:
                ttk.Button(tools, text="Critical current check…", command=latch_open_iv["fn"]).pack(side="left")
        state = ttk.Label(row, text="")
        state.pack(side="left", padx=(0, int(8 * scale)))
        if latch_reset["fn"] is not None:
            def reset():
                state.configure(text="Resetting…")
                btn.configure(state="disabled")

                def done(ok, result):
                    try:
                        state.configure(text="Bias cycled." if ok else "Reset failed (see Log).")
                        btn.configure(state="normal")
                    except tk.TclError:
                        pass
                latch_reset["fn"](done)
            btn = ttk.Button(row, text="Reset (bias to 0 and back)", command=reset)
            btn.pack(side="left", padx=(0, int(6 * scale)))

        def ok():  # stays closed until counts come back
            _latch["win"], _latch["dismissed"] = None, True
            win.destroy()
        ttk.Button(row, text="OK", command=ok).pack(side="left")
        win.protocol("WM_DELETE_WINDOW", ok)
        win.update_idletasks()
        x = top.winfo_rootx() + (top.winfo_width() - win.winfo_reqwidth()) // 2
        y = top.winfo_rooty() + (top.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        _latch["win"] = win
    except tk.TclError:
        _latch["win"] = None


# -- photodiode saturation (Kendall, 2026-12-21) -------------------------------
SATURATION_V = 9.5  # default: the PDA10CS2 tops out near 10 V into the DAQ's high-impedance input
_saturation = {"win": None}


def saturation_limit(pd):
    """Volts at or above which a photodiode counts as saturated (profile: saturation_v)."""
    try:
        return float((pd or {}).get("saturation_v") or SATURATION_V)
    except (TypeError, ValueError):
        return SATURATION_V


def saturated_count(values, pd):
    """How many readings are at or above the photodiode's saturation level."""
    import numpy as np
    v = np.asarray(values, dtype=float)
    return int(np.sum(np.isfinite(v) & (v >= saturation_limit(pd))))


def warn_if_saturated(widget, values, pd, what="scan"):
    """Open (or refresh) a "photodiode saturated" window when any reading is
    at its saturation level. Returns True if saturated. Never stops the scan."""
    n = saturated_count(values, pd)
    if not n:
        return False
    name = (pd or {}).get("name", "photodiode")
    limit = saturation_limit(pd)
    text = (f"The {name} reads {limit:g} V or more on {n} point{'s' if n != 1 else ''} of this {what}: it is "
            "saturated there, so the brightest spots are flat-topped (and a fit or Optimize can miss the "
            f"center). Lower its gain or the light. The {what} keeps running.")
    logging.getLogger(__name__).warning("%s saturated (%d points >= %g V) during %s", name, n, limit, what)
    widget.after(10, lambda: _show_saturated(widget, f"{name} saturated", text))
    return True


def _show_saturated(widget, title, text):
    import tkinter as tk
    from tkinter import ttk
    win = _saturation["win"]
    try:
        if win is not None and win.winfo_exists():
            win.title(title)
            win.msg.configure(text=text)
            win.lift()
            return
    except tk.TclError:
        pass
    try:
        top = widget.winfo_toplevel()
        win = tk.Toplevel(top)
        win.title(title)
        win.transient(top)
        win.resizable(False, False)
        scale = max(1.0, win.winfo_fpixels("1i") / 96.0)
        body = ttk.Frame(win, padding=int(14 * scale))
        body.pack(fill="both", expand=True)
        win.msg = ttk.Label(body, text=text, wraplength=int(360 * scale), justify="left")
        win.msg.pack(anchor="w")
        ttk.Button(body, text="OK", command=win.destroy).pack(anchor="e", pady=(int(10 * scale), 0))
        win.update_idletasks()
        x = top.winfo_rootx() + (top.winfo_width() - win.winfo_reqwidth()) // 2
        y = top.winfo_rooty() + (top.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        _saturation["win"] = win
    except tk.TclError:
        pass
