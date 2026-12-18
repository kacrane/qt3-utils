"""
Power calibration tab's "Files..." dialog: the saved calibrations for one
detector, where one can be flagged outdated (or the flag cleared).
"""

import logging
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import FgLabel, ToolTip

logger = logging.getLogger("qt3utils.applications.qt3microscope.panels.power_calibrate")  # same Log name as before


class CalibrationFilesDialog:
    """The saved calibrations for one detector, newest first. Flag one as
    outdated (e.g. after an alignment change): it still loads, but the power
    panel shows its readings in red as not to be trusted until a newer
    calibration is saved. The flag can be cleared again."""

    COLS = ("saved", "optics", "gain", "state")

    def __init__(self, tab):
        self.tab = tab
        self.panel = tab.panel
        self.cal = tab.cal
        self.name = tab.name()
        px = tab.px
        self.win = tk.Toplevel(tab.win)
        self.win.title(f"{self.name} calibrations")
        self.win.configure(bg=C.bg)
        self.win.transient(tab.win.winfo_toplevel())
        FgLabel(self.win, text=f"{self.name} calibrations, newest first. The power panel uses the newest one that "
                              "matches the laser, optics and gain. Flag one outdated after an alignment change: its "
                              "readings show in red, not to be trusted, until you save a new calibration.",
               wraplength=px(620), justify="left").pack(fill="x", padx=10, pady=(8, 4))
        box = ttk.Frame(self.win)
        box.pack(fill="both", expand=True, padx=10)
        self.tree = ttk.Treeview(box, columns=self.COLS, show="headings", height=12, selectmode="browse")
        for c, title, w in zip(self.COLS, ("Saved", "Laser / optics", "Gain", "State"), (140, 260, 70, 220)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=px(w), anchor="w")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("outdated", foreground=C.faint)
        self.tree.tag_configure("inuse", foreground=C.green)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._buttons())
        row = ttk.Frame(self.win)
        row.pack(fill="x", padx=10, pady=8)
        ttk.Label(row, text="Note").pack(side="left")
        self.ent_note = ttk.Entry(row, width=30)
        self.ent_note.pack(side="left", padx=4)
        ToolTip(self.ent_note, "Why it is outdated (optional), e.g. 'objective re-centered'. Saved in the file.")
        self.btn_flag = ttk.Button(row, text="Flag outdated", command=lambda: self._set(True))
        self.btn_flag.pack(side="left", padx=4)
        self.btn_clear = ttk.Button(row, text="Clear flag", command=lambda: self._set(False))
        self.btn_clear.pack(side="left")
        ttk.Button(row, text="Close", command=self.win.destroy).pack(side="right")
        self.files = {}
        self.fill()

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        self.files = {}
        in_use = self.panel.cal_paths.get(self.name)
        for info in self.panel.library():
            if self.name not in info.optics:
                continue
            gains = info.gains.get(self.name) or []
            gain = ", ".join(f"{g} dB" for g in gains) or "unknown"
            if info.outdated:
                note = info.outdated.get("note") or ""
                state = "outdated" + (f": {note}" if note else "")
                tag = "outdated"
            elif in_use is not None and Path(in_use).resolve() == info.path.resolve():
                state, tag = "in use now", "inuse"
            else:
                state, tag = "", ""
            iid = self.tree.insert("", "end", values=(info.saved.strftime("%Y-%m-%d %H:%M"),
                                                      "; ".join(info.optics[self.name]), gain, state),
                                   tags=(tag,) if tag else ())
            self.files[iid] = info
        self._buttons()

    def _selected(self):
        sel = self.tree.selection()
        return self.files.get(sel[0]) if sel else None

    def _buttons(self):
        info = self._selected()
        self.btn_flag.configure(state="normal" if (info is not None and not info.outdated) else "disabled")
        self.btn_clear.configure(state="normal" if (info is not None and info.outdated) else "disabled")

    def _set(self, outdated):
        info = self._selected()
        if info is None:
            return
        try:
            self.cal.set_outdated(info.path, outdated, self.ent_note.get().strip())
        except Exception as e:
            messagebox.showerror("Calibration files", f"Could not change {info.path.name}: {e}", parent=self.win)
            return
        logger.info("%s %s as outdated", "flagged" if outdated else "cleared", info.path)
        self.tab.msg.set(f"{info.path.name} {'flagged outdated' if outdated else 'no longer flagged'}")
        self.panel.load_newest()
        self.panel.refresh_status()
        if not self.tab.dirty:
            self.tab.start_points()  # follow the calibration now in use
        self.fill()
