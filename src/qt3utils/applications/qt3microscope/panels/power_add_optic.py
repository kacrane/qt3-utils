"""
Power panel's "Add..." dialog: add a new optic (e.g. a dichroic) to a slot.

Give it a name and, optionally, the vendor's curve (a CSV or text export:
wavelength in column 1, transmission and/or reflection after it, in % or as
fractions). With a curve, readings are corrected for the optic at each
wavelength; without one it counts as 100%, which is fine when you calibrate
with it installed. Added optics are kept on this PC (see powercal.paths), so a
git pull never removes them.
"""

import logging
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from qt3utils.applications.qt3microscope.theme import C
from qt3utils.applications.qt3microscope.widgets import FgLabel, ToolTip
from qt3utils.powercal import paths

logger = logging.getLogger("qt3utils.applications.qt3microscope.panels.power_cal")

KINDS = {"Transmission": "T", "Reflection": "R"}


class AddOpticDialog:
    def __init__(self, parent, slot, existing, on_added):
        self.slot = slot
        self.existing = list(existing)
        self.on_added = on_added
        self.curve_path = None
        self.win = tk.Toplevel(parent)
        self.win.title(f"Add {slot.lower()}")
        self.win.configure(bg=C.bg)
        self.win.transient(parent.winfo_toplevel())
        self.win.resizable(False, False)
        frm = ttk.Frame(self.win, padding=10)
        frm.pack(fill="both", expand=True)

        FgLabel(frm, text=f"Add an optic to the {slot} list on this PC. Calibrations are kept per optic, so "
                          "calibrate again after you install it.", wraplength=420, justify="left") \
            .grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        ttk.Label(frm, text="Name").grid(row=1, column=0, sticky="w")
        self.ent_name = ttk.Entry(frm, width=24)
        self.ent_name.grid(row=1, column=1, sticky="w", padx=4)
        ToolTip(self.ent_name, "The part number, e.g. FF560-Di01. It names the calibration files.")

        ttk.Label(frm, text="Curve").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.lbl_file = FgLabel(frm, text="none (counts as 100%)", fg=C.muted, anchor="w")
        self.lbl_file.grid(row=2, column=1, sticky="w", padx=4, pady=(6, 0))
        ttk.Button(frm, text="Browse...", command=self.browse).grid(row=2, column=2, sticky="e", pady=(6, 0))

        cols = ttk.Frame(frm)
        cols.grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(cols, text="Column 2 is").pack(side="left")
        self.col2 = tk.StringVar(value="Transmission")
        ttk.Combobox(cols, textvariable=self.col2, state="readonly", width=13,
                     values=list(KINDS)).pack(side="left", padx=4)
        ttk.Label(cols, text="  column 3 is").pack(side="left")
        self.col3 = tk.StringVar(value="not used")
        ttk.Combobox(cols, textvariable=self.col3, state="readonly", width=13,
                     values=["not used"] + list(KINDS)).pack(side="left", padx=4)
        FgLabel(frm, text="Column 1 is the wavelength (nm). Use the 45° unpolarized (average) curve. Header and "
                          "note lines are skipped; save an Excel sheet as CSV first.",
                fg=C.muted, wraplength=420, justify="left").grid(row=4, column=0, columnspan=3, sticky="w",
                                                                pady=(4, 0))
        self.lbl_check = FgLabel(frm, text="", fg=C.muted, wraplength=420, justify="left")
        self.lbl_check.grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))

        btns = ttk.Frame(frm)
        btns.grid(row=6, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Cancel", command=self.win.destroy).pack(side="right")
        ttk.Button(btns, text="Add", command=self.add).pack(side="right", padx=6)
        for v in (self.col2, self.col3):
            v.trace_add("write", lambda *_: self._check())
        self.ent_name.focus_set()

    def _curve(self):
        if self.curve_path is None:
            return None
        col3 = KINDS.get(self.col3.get())
        return paths.read_curve_file(self.curve_path, KINDS[self.col2.get()], col3)

    def _check(self):
        """Show what the curve file reads as, so a wrong column choice is seen before Add."""
        if self.curve_path is None:
            self.lbl_check.config(text="", fg=C.muted)
            return True
        try:
            wl, t, r = self._curve()
        except (OSError, ValueError) as e:
            self.lbl_check.config(text=f"Can't read the curve: {e}", fg=C.red)
            return False
        self.lbl_check.config(text=f"{len(wl)} wavelengths, {wl[0]:g}-{wl[-1]:g} nm. "
                                   f"Transmission {t.min():.0f}-{t.max():.0f}%, reflection {r.min():.0f}-"
                                   f"{r.max():.0f}%.", fg=C.muted)
        return True

    def browse(self):
        f = filedialog.askopenfilename(parent=self.win, title="Curve file",
                                       filetypes=[("CSV or text", "*.csv *.txt *.dat"), ("All files", "*.*")])
        if not f:
            return
        self.curve_path = Path(f)
        self.lbl_file.config(text=self.curve_path.name, fg=C.fg)
        if not self.ent_name.get().strip():
            self.ent_name.insert(0, self.curve_path.stem.split(" ")[0])
        self._check()

    def add(self):
        name = self.ent_name.get().strip()
        why = paths.check_optic_name(name, self.existing)
        if why:
            messagebox.showerror("Add", why, parent=self.win)
            return
        if not self._check():
            messagebox.showerror("Add", self.lbl_check.cget("text"), parent=self.win)
            return
        try:
            paths.add_optic(self.slot, name, self._curve(),
                            source=self.curve_path.name if self.curve_path else "")
        except OSError as e:
            messagebox.showerror("Add", f"Could not save it: {e}", parent=self.win)
            return
        logger.info("added %s to %s (%s)", name, self.slot, f"curve {self.curve_path}" if self.curve_path
                    else "no curve")
        self.win.destroy()
        self.on_added(name)
