"""
QT3 Microscope: one window for the whole microscope.

A status strip along the top, measurement tabs in the middle, a scope
strip along the bottom and a folding instrument drawer on the right.
Instruments are added step by step: laser and power (step 2), the scope
strip, formerly qdlscope (step 3), and the stage, formerly qdlmove, and
flip mirrors (step 4), and the Camera tab (qt3camera). A drawer section without a panel yet says which
later step fills it in.
All hardware calls go through the instrument hub (hub.py): one worker
thread per device, so a slow device never freezes the window.

One program and one branch serve both microscopes. The setup profile
(config_files/VQLM.yaml or TQLM.yaml) decides which instruments appear,
so setup differences live in the profiles, not in separate branches.

Desktop shortcut (no terminal window): run make_desktop_shortcut.ps1 once.
Terminal output goes to the Log section under the scope instead.

File > Preferences chooses light or dark colors and the setup profile
(prefs.py); both apply on the next start, and the dialog can restart.

Run:  python -m qt3utils.applications.qt3microscope.main
      python -m qt3utils.applications.qt3microscope.main --setup TQLM
      python -m qt3utils.applications.qt3microscope.main --config my_profile.yaml
"""

import argparse
import logging
import os
import sys
import time
import tkinter as tk
from tkinter import ttk

import yaml

if __package__ in (None, ""):  # run as a plain script: put .../src on the path
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.abspath(os.path.join(_here, "..", "..", "..")))

from qt3utils.applications.qt3microscope import console
from qt3utils.applications.qt3microscope.hub import Hub
from qt3utils.applications.qt3microscope.widgets import (CollapsibleSection, ScrollableFrame,
                                                         StatusChip, ToolTip, XYMicrometerBox)
from qt3utils.applications.qt3microscope import prefs as prefs_mod
from qt3utils.applications.qt3microscope import statefiles
from qt3utils.applications.qt3microscope import theme
from qt3utils.applications.qt3microscope.theme import C

# Catch everything that would go to a terminal before logging is set up, so
# the Log section under the scope shows it (the desktop shortcut runs
# pythonw.exe, which has no terminal window).
console.install()
logger = logging.getLogger(__name__)
logging.basicConfig()

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(APP_DIR, "config_files")
ICON_PATH = os.path.join(APP_DIR, "QT3logo.ico")
DEFAULT_SETUP = "VQLM"
APP_ID = "QT3.Microscope"  # Windows taskbar ID; must match make_desktop_shortcut.ps1

# Window state (step 8): size, drawer width, folded sections and popped-out
# windows. The size and drawer width always come back; the folded sections,
# popped-out windows and open tab only if the program reopens within
# statefiles.RESTORE_WITHIN_S, otherwise the profile defaults apply.
STATE_SAVE_EVERY_MS = 60_000

LOG_PATH = os.path.join(os.path.expanduser("~"), ".qt3utils", "qt3microscope.log")
try:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    _fh = logging.FileHandler(LOG_PATH)
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    # On the qt3utils logger, so warnings from the panels and hardware reach the file too.
    logging.getLogger("qt3utils").addHandler(_fh)
except OSError:
    pass
logger.setLevel(logging.INFO)


def set_verbose_logging(verbose):
    """File > Preferences > Verbose logging: every qt3utils message down to
    DEBUG goes to the Log section and qt3microscope.log. Off: this window's own
    messages from INFO up, other modules' from WARNING up (as before)."""
    logging.getLogger("qt3utils").setLevel(logging.DEBUG if verbose else logging.NOTSET)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    if verbose:
        logger.info("Verbose logging is on (File > Preferences).")


def profile_path(setup=None, path=None):
    """The profile file to read. An explicit path wins over the setup name."""
    return path or os.path.join(CONFIG_DIR, f"{(setup or DEFAULT_SETUP).upper()}.yaml")


def load_profile(setup=None, path=None):
    """Read a setup profile. An explicit path wins over the setup name."""
    with open(profile_path(setup, path), "r", encoding="utf-8") as f:  # Windows would read it as cp1252
        return yaml.safe_load(f)["QT3MICROSCOPE"]


class MicroscopeWindow:
    def __init__(self, window, profile, path=None, prefs=None, config_locked=False):
        self.window = window
        self.profile = profile
        self.profile_path = path or profile_path(profile.get("setup"))
        self.prefs = prefs or prefs_mod.load()
        self.config_locked = config_locked
        self.setup = profile.get("setup", "?")
        self.sections = {}
        self.panels = {}        # drawer section key -> its panel (see PANELS)
        self.chips = {}
        self.popped = {}        # drawer section key -> placeholder left in the drawer
        # Pixel sizes below are written for a 96 dpi screen; scale them to this one.
        self.scale = max(1.0, window.winfo_fpixels("1i") / 96.0)
        self.state_file = f"qt3microscope_window_{self.setup}.json"
        self.saved, self.recent = self._load_state()

        window.title(profile.get("title", f"QT3 Microscope — {self.setup}"))
        w, h = (int(v) for v in profile.get("geometry", "1440x900").split("x"))
        window.geometry(self.saved.get("geometry") or f"{self.px(w)}x{self.px(h)}")
        window.minsize(self.px(1100), self.px(700))
        if self.saved.get("zoomed", profile.get("start_maximized", True)):
            try:
                window.state("zoomed")  # Windows
            except tk.TclError:
                pass
        if os.path.exists(ICON_PATH):
            try:
                # default= also gives popped-out windows and message boxes the icon.
                window.iconbitmap(default=ICON_PATH)
            except tk.TclError:
                pass  # .ico only works on Windows; other systems keep the default icon

        self.hub = Hub(window)  # before the body: the XY micrometer box uses it
        self.hub.setup = self.setup  # the SuperK link names this microscope to the other PC
        from qt3utils.applications.qt3microscope.readings import Readings
        self.hub.readings = Readings()  # live readings for Tools > Power meter
        self.meter = None
        js_cfg = (self.profile.get("hardware") or {}).get("joystick")
        if js_cfg:  # one USB joystick shared by the XY box and the piezos
            from qt3utils.applications.qt3microscope.joystick_control import JoystickControl
            self.hub.joystick = JoystickControl(window, js_cfg, setup=self.setup)
        self._build_menu()
        self._build_status_strip()
        self._build_body()
        self._build_footer()
        self._attach_panels()
        self._fill_tools_menu()
        window.protocol("WM_DELETE_WINDOW", self.quit)
        window.after(300, self._restore_late)
        window.after(STATE_SAVE_EVERY_MS, self._autosave)
        logger.info("QT3 Microscope opened with setup %s", self.setup)

    def px(self, value):
        """Convert a 96 dpi pixel size to this screen."""
        return int(round(value * self.scale))

    # ----- top -------------------------------------------------------------
    def _build_menu(self):
        bar = tk.Menu(self.window)
        file_menu = tk.Menu(bar, tearoff=0)
        file_menu.add_command(label="Preferences…", command=self.open_preferences)
        file_menu.add_command(label="Restart", command=self.restart)
        file_menu.add_separator()
        file_menu.add_command(label="Quit", command=self.quit)
        bar.add_cascade(label="File", menu=file_menu)

        view = tk.Menu(bar, tearoff=0)
        view.add_command(label="Open all drawer sections", command=lambda: self._set_all(True))
        view.add_command(label="Fold all drawer sections", command=lambda: self._set_all(False))
        view.add_command(label="Bring all windows back to the drawer", command=self._pop_in_all)
        view.add_separator()
        self.drawer_shown = tk.BooleanVar(value=True)
        view.add_checkbutton(label="Show instrument drawer", variable=self.drawer_shown,
                             command=self._toggle_drawer)
        # Drawer sections to show; filled in once the drawer is built.
        self.sections_menu = tk.Menu(view, tearoff=0)
        view.add_cascade(label="Drawer sections", menu=self.sections_menu)
        bar.add_cascade(label="View", menu=view)

        # Tools: windows and tabs for measurements that aren't a drawer section.
        # Filled in once the panels exist (_fill_tools_menu).
        self.tools_menu = tk.Menu(bar, tearoff=0)
        bar.add_cascade(label="Tools", menu=self.tools_menu)

        help_menu = tk.Menu(bar, tearoff=0)
        help_menu.add_command(label="User Manual", command=self.open_user_manual)
        bar.add_cascade(label="Help", menu=help_menu)
        self.window.config(menu=bar)

    def _fill_tools_menu(self):
        """Tools menu (Kendall 2026-12-29): Power meter, plus the power
        calibration and the SNSPD critical current check where this setup has
        them. The buttons in the drawer sections still open them too."""
        menu = self.tools_menu
        menu.add_command(label="Power meter…", command=self.open_meter)
        power = self.panels.get("power")
        snspd = self.panels.get("snspd")
        extra = []
        if power is not None and hasattr(power, "open_calibrate"):
            extra.append(("Power calibration…", power.open_calibrate))
        if snspd is not None and hasattr(snspd, "open_iv"):
            extra.append(("SNSPD critical current check…", snspd.open_iv))
        if extra:
            menu.add_separator()
        for label, fn in extra:
            menu.add_command(label=label, command=fn)

    def open_meter(self):
        if self.meter is not None:
            self.meter.lift()
            return
        from qt3utils.applications.qt3microscope.panels.meter import MeterWindow

        def closed():
            self.meter = None
        self.meter = MeterWindow(self.window, self.hub.readings, setup=self.setup, scale=self.scale,
                                 on_close=closed)

    def _build_status_strip(self):
        strip = tk.Frame(self.window, bd=1, relief="raised", padx=6, pady=4)
        strip.pack(side="top", fill="x")
        self.chip_order = []
        for item in self.profile.get("status", []):
            if item.get("hidden"):  # hidden: true leaves the chip out
                continue
            # problems_only: true shows the chip only while it is orange or red
            # (its value is already in the drawer).
            chip = StatusChip(strip, item["label"], problems_only=bool(item.get("problems_only")))
            chip.on_visibility = self._repack_chips
            self.chips[item["key"]] = chip
            self.chip_order.append(chip)
        self._repack_chips()

    def _repack_chips(self):
        for chip in self.chip_order:
            chip.pack_forget()
        for chip in self.chip_order:
            if chip.wanted:
                chip.pack(side="left", padx=3)

    # ----- middle ----------------------------------------------------------
    def _build_body(self):
        self.hpane = ttk.PanedWindow(self.window, orient="horizontal")
        self.hpane.pack(side="top", fill="both", expand=True)

        # Left side: measurement tabs fill the space above the bottom strip.
        # The bottom strip has no sash, so folding the scope gives its room
        # back to the tabs.
        left = ttk.Frame(self.hpane)
        self.hpane.add(left, weight=1)
        self._build_bottom_strip(left).pack(side="bottom", fill="x")

        self.tabs = ttk.Notebook(left)
        self.tab_pages = {}
        for name in self.profile.get("measurements", ["Image scan"]):
            page = ttk.Frame(self.tabs)
            ttk.Label(page, text=f"{name}\n\nNot connected yet: this tab comes in a later step.",
                      foreground=C.muted, justify="left").pack(anchor="nw", padx=20, pady=20)
            self.tabs.add(page, text=f"  {name}  ")
            self.tab_pages[name] = page
        self.tabs.pack(side="top", fill="both", expand=True)
        # Panels can open their own closable tabs (power calibration).
        self.hub.notebook = self.tabs
        self.hub.tab_pages = self.tab_pages

        self.drawer = self._build_drawer(self.hpane)
        self.hpane.add(self.drawer, weight=0)
        self.window.after(50, self._place_sash)

    def _place_sash(self):
        width = self.saved.get("drawer_width") or self.px(self.profile.get("drawer_width", 390))
        if hasattr(self, "drawer_scroll"):
            # Widen the drawer if its contents need it (e.g. an enlarged reading).
            self.window.update_idletasks()
            need = (self.drawer_scroll.inner.winfo_reqwidth()
                    + self.drawer_scroll.bar.winfo_reqwidth() + self.px(4))
            width = max(width, need)
        try:
            self.hpane.sashpos(0, max(self.px(500), self.window.winfo_width() - width))
        except tk.TclError:
            pass

    def _build_bottom_strip(self, parent):
        bottom = self.profile.get("bottom", {})
        outer = ttk.Frame(parent)
        # Drag bar along the top of the strip: drag up or down to change the
        # height of the scope plot (remembered in the window state).
        self.scope_grip = tk.Frame(outer, height=self.px(6), cursor="sb_v_double_arrow", bg=C.border)
        self.scope_grip.pack(side="top", fill="x")
        self.scope_grip.bind("<ButtonPress-1>", self._grip_press)
        self.scope_grip.bind("<B1-Motion>", self._grip_drag)
        self.scope_grip.bind("<ButtonRelease-1>", lambda e: self.save_state())
        frame = ttk.Frame(outer)  # scope, and the XY micrometers on TQLM
        frame.pack(side="top", fill="x")
        self.scope_frame = frame

        scope = CollapsibleSection(frame, bottom.get("scope_label", "Scope"),
                                   start_open=self._start_open("scope", True),
                                   on_popout=lambda: self.toggle_popout("scope"),
                                   back_text="↙ Back to main window")
        scope.pack(side="left", fill="both", expand=True, anchor="s")
        ttk.Label(scope.body, text="Count rate and trace go here (scope step).",
                  foreground=C.muted).pack(anchor="w", pady=30)
        self.sections["scope"] = scope

        if bottom.get("xy_micrometers", False):
            ms_cfg = (self.profile.get("hardware") or {}).get("microstage")
            self.xy_box = None
            if ms_cfg:
                try:
                    from qt3utils.applications.qt3microscope.panels.microstage import MicrostagePanel
                    self.xy_box = MicrostagePanel(frame, self.hub, ms_cfg, setup=self.setup, scale=self.scale,
                                                  set_status=self._chip_setter("micrometers"))
                except Exception:
                    logger.exception("XY micrometer box failed to start")
            if self.xy_box is None:  # no hardware in the profile: layout only
                self.xy_box = XYMicrometerBox(frame, start_locked=True)
            # Packed before the scope so the scope's plot can never squeeze it off screen.
            # fill="y": the drag bar above the strip changes the height of the
            # micrometer box together with the scope (Kendall, 2026-12-02).
            self.xy_box.pack(side="right", fill="y", before=scope)

        # Log under the scope: what used to go to the terminal window. Folded
        # by default; its header counts errors and warnings.
        log = CollapsibleSection(outer, "Log", start_open=self._start_open("log", False))
        log.pack(side="top", fill="x")
        self.sections["log"] = log
        try:
            from qt3utils.applications.qt3microscope.panels.log import LogPanel
            self.log_panel = self.panels["log"] = LogPanel(log, scale=self.scale)
        except Exception as e:
            logger.exception("log panel failed to start")
            ttk.Label(log.body, text=f"Could not start the log: {e}", foreground=C.red).pack(anchor="w")
        return outer

    def _grip_press(self, event):
        panel = self.panels.get("scope")
        self._grip_start = (event.y_root, panel.plot_height() if panel else None)

    def _grip_drag(self, event):
        y0, h0 = getattr(self, "_grip_start", (None, None))
        panel = self.panels.get("scope")
        if h0 is None or panel is None or "scope" in self.popped:
            return
        if not self.sections["scope"].is_open:
            self.sections["scope"].set_open(True)
        top = max(self.px(110), int(self.window.winfo_height() * 0.75))
        panel.set_plot_height(min(top, max(self.px(90), h0 - (event.y_root - y0))))

    def _build_drawer(self, parent):
        outer = ttk.Frame(parent, width=self.px(self.profile.get("drawer_width", 390)))
        head = ttk.Frame(outer, padding=(8, 6))
        head.pack(fill="x")
        ttk.Label(head, text="Instruments", font=("TkDefaultFont", 10, "bold")).pack(side="left")
        fold = ttk.Button(head, text="⇕", width=3, command=self._toggle_all)
        fold.pack(side="right")
        ToolTip(fold, "Fold all sections, or open all if they are all folded")

        scroll = ScrollableFrame(outer)
        scroll.pack(fill="both", expand=True)
        self.drawer_scroll = scroll
        self.drawer_order = []
        self.section_shown = {}
        for item in self.profile.get("drawer", []):
            key = item["key"]
            sec = CollapsibleSection(scroll.inner, item["label"],
                                     start_open=self._start_open(key, item.get("open", False)),
                                     on_popout=lambda k=key: self.toggle_popout(k))
            # hidden: true leaves a section out of the drawer at every launch;
            # View > Drawer sections can still show it for that session.
            shown = False if item.get("hidden") else self.saved.get("shown", {}).get(key, True)
            var = tk.BooleanVar(value=shown)
            self.section_shown[item["key"]] = var
            self.drawer_order.append(item["key"])
            self.sections_menu.add_checkbutton(label=item["label"], variable=var,
                                               command=self._repack_drawer)
            note = item.get("note", "Not connected yet.")
            ttk.Label(sec.body, text=note, foreground=C.muted, wraplength=self.px(330),
                      justify="left").pack(anchor="w")
            self.sections[item["key"]] = sec
        self.logo = self._make_logo(scroll.inner)
        self._repack_drawer()
        return outer

    def _make_logo(self, parent):
        """QT3 / UW logo under the drawer sections (black and purple #32006e;
        white and #e8e3d3 in dark mode). It sits right after the last section, so
        opening sections pushes it down out of view."""
        path = os.path.join(APP_DIR, "images", "qt3_uw_logo_dark.png" if getattr(C, "dark", False)
                            else "qt3_uw_logo_light.png")
        try:
            from PIL import Image, ImageTk
            img = Image.open(path)
            width = self.px(230)
            img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
            self._logo_image = ImageTk.PhotoImage(img)
        except Exception as e:
            logger.info("No logo: %s", e)
            return None
        return ttk.Label(parent, image=self._logo_image)

    def _repack_drawer(self):
        """Show the drawer sections that are switched on, in profile order."""
        for key in self.drawer_order:
            if key not in self.popped:
                self.sections[key].pack_forget()
            else:
                self.popped[key].pack_forget()
        for key in self.drawer_order:
            if not self.section_shown[key].get():
                continue
            if key in self.popped:  # its own window; a note in the drawer says where it went
                self.popped[key].pack(fill="x", padx=6, pady=3)
            else:
                self.sections[key].pack(fill="x", padx=6, pady=3)
        if getattr(self, "logo", None) is not None:  # always after the last section
            self.logo.pack_forget()
            self.logo.pack(pady=(self.px(18), self.px(12)))

    def _toggle_all(self):
        """⇕ in the drawer header: fold everything if anything is open, else open all."""
        any_open = any(sec.is_open for key, sec in self.sections.items()
                       if key not in ("scope", "log") and key not in self.popped
                       and key in self.section_shown and self.section_shown[key].get())
        self._set_all(not any_open)

    def _set_all(self, value):
        for key, sec in self.sections.items():
            if key not in ("scope", "log") and key not in self.popped:
                sec.set_open(value)

    def _toggle_drawer(self):
        if self.drawer_shown.get():
            self.hpane.add(self.drawer, weight=0)
            self.window.after(20, self._place_sash)
        else:
            self.hpane.forget(self.drawer)

    # ----- status chips: click to go to the instrument ----------------------
    # Chip key -> drawer/bottom section key, where the two differ.
    CHIP_SECTIONS = {"counts": "scope", "piezo": "stage", "snspd_temp": "scope"}
    CHIP_TABS = {"camera": "Camera"}

    def go_to(self, chip_key):
        """A chip was clicked: open its section (showing the drawer or the
        section first if needed), bring it into view and blink its header."""
        if chip_key == "micrometers" and getattr(self, "xy_box", None) is not None:
            self._flash_frame(self.xy_box)
            return
        tab = self.CHIP_TABS.get(chip_key)
        if tab and tab in self.tab_pages:
            try:
                self.tabs.select(self.tab_pages[tab])
            except tk.TclError:
                pass
            return
        key = self.CHIP_SECTIONS.get(chip_key, chip_key)
        sec = self.sections.get(key)
        if sec is None:
            return
        if key in self.popped:  # in its own window: raise that window
            try:
                self.window.tk.call("wm", "deiconify", sec._w)
                self.window.tk.call("raise", sec._w)
            except tk.TclError:
                pass
            sec.flash()
            return
        if key in self.section_shown:
            if not self.drawer_shown.get():
                self.drawer_shown.set(True)
                self._toggle_drawer()
            if not self.section_shown[key].get():
                self.section_shown[key].set(True)
                self._repack_drawer()
        sec.set_open(True)
        if key in self.section_shown:
            self.window.after(30, lambda: self._scroll_drawer_to(sec))
        sec.flash()

    def _scroll_drawer_to(self, sec):
        """Scroll the drawer just enough that the section's top is in view."""
        try:
            self.window.update_idletasks()
            canvas = self.drawer_scroll.canvas
            total = max(1, self.drawer_scroll.inner.winfo_height())
            view = canvas.winfo_height()
            top = sec.winfo_y()
            first, last = canvas.yview()
            shown_top, shown_bottom = first * total, last * total
            bottom = top + min(sec.winfo_height(), view)
            if top < shown_top or bottom > shown_bottom:
                canvas.yview_moveto(max(0.0, (top - self.px(4)) / total))
        except tk.TclError:
            pass

    def _flash_frame(self, frame, times=3):
        """Blink a ttk frame's background (the XY micrometer box)."""
        style = ttk.Style(self.window)
        style.configure("Flash.TFrame", background=C.amber)
        try:
            normal = frame.cget("style") or ""
        except tk.TclError:
            return

        def step(n):
            if n >= 2 * times:
                frame.configure(style=normal)
                return
            frame.configure(style="Flash.TFrame" if n % 2 == 0 else normal)
            self.window.after(220 if n % 2 == 0 else 160, lambda: step(n + 1))
        step(0)

    # ----- pop-out (step 8) -------------------------------------------------
    def toggle_popout(self, key):
        if key in self.popped:
            self.pop_in(key)
        else:
            self.pop_out(key)

    def pop_out(self, key, geometry=None):
        """Move a drawer section into its own window. The panel keeps running:
        Tk's "wm manage" turns the same frame into a window, so nothing is
        rebuilt and no hardware connection is touched."""
        if key in self.popped:
            return
        sec = self.sections[key]
        self.window.update_idletasks()
        width = max(sec.winfo_width(), sec.winfo_reqwidth())
        x0 = sec.winfo_rootx()
        sec.pack_forget()
        sec.set_popped(True)
        try:
            self.window.wm_manage(sec)
        except tk.TclError as e:
            logger.warning("could not pop out %s: %r", key, e)
            sec.set_popped(False)
            self._repack_drawer()
            return
        title = f"{sec.title_text} — QT3 Microscope {self.setup}"
        tk_call = self.window.tk.call
        tk_call("wm", "title", sec._w, title)
        tk_call("wm", "protocol", sec._w, "WM_DELETE_WINDOW",
                self.window.register(lambda: self.pop_in(key)))
        if os.path.exists(ICON_PATH):
            try:
                tk_call("wm", "iconbitmap", sec._w, ICON_PATH)
            except tk.TclError:
                pass
        self.window.update_idletasks()
        if not geometry:
            # Open it just left of the drawer, the size it needs, each new one
            # a little lower than the last so they don't hide each other.
            height = sec.winfo_reqheight()
            x = max(0, x0 - width - self.px(20)) if key != "scope" else x0
            y = self.window.winfo_rooty() + self.px(80 + 40 * len(self.popped))
            geometry = f"{width}x{height}+{x}+{y}"
        tk_call("wm", "geometry", sec._w, geometry)

        if key == "scope":  # the placeholder stays where the scope was
            note = ttk.Frame(self.scope_frame, padding=(8, 4), relief="solid", borderwidth=1)
            note.pack(side="left", fill="x", expand=True, anchor="s")
            self.scope_grip.pack_forget()
        else:
            note = ttk.Frame(self.drawer_scroll.inner, padding=(8, 4), relief="solid", borderwidth=1)
        ttk.Label(note, text=f"{sec.title_text}  ↗", foreground=C.muted).pack(side="left")
        ttk.Button(note, text="Bring back", command=lambda: self.pop_in(key)).pack(side="right")
        ttk.Button(note, text="Show", width=6,
                   command=lambda: tk_call("raise", sec._w)).pack(side="right", padx=4)
        self.popped[key] = note
        self._repack_drawer()
        logger.info("popped out %s", key)
        self._panel_moved(key)

    def pop_in(self, key):
        """Put a popped-out section back in the drawer."""
        note = self.popped.pop(key, None)
        if note is None:
            return
        sec = self.sections[key]
        try:
            self.window.wm_forget(sec)
        except tk.TclError:
            pass
        note.destroy()
        sec.set_popped(False)
        if key == "scope":
            sec.pack(side="left", fill="both", expand=True, anchor="s")
            self.scope_grip.pack(side="top", fill="x", before=self.scope_frame)
            panel = self.panels.get("scope")
            if panel is not None:
                panel.set_plot_height(panel.plot_height())  # its main-window height, not the popped size
        self._repack_drawer()
        self._panel_moved(key)
        self.window.after(20, self._place_sash)

    def _panel_moved(self, key):
        panel = self.panels.get(key)
        if hasattr(panel, "rebind_keys"):
            panel.rebind_keys()

    def _pop_in_all(self):
        for key in list(self.popped):
            self.pop_in(key)

    # ----- saved window state (step 8) -------------------------------------
    def _fresh_start(self):
        """The window reopened after more than statefiles.RESTORE_WITHIN_S (or for the
        first time): open the profile's fresh_start tab and put the flip
        mirrors in its preset (VQLM: Camera tab, "WL - Camera", 2026-12-02)."""
        fresh = self.profile.get("fresh_start") or {}
        tab = fresh.get("tab")
        if tab in self.tab_pages:
            try:
                self.tabs.select(self.tab_pages[tab])
            except tk.TclError:
                pass
        preset = fresh.get("preset")
        fp = self.panels.get("flippers")
        if preset and fp is not None:
            logger.info("fresh start: flip mirrors to %r", preset)
            fp.apply_preset_on_connect(preset)

    def _load_state(self):
        """Returns (saved state, whether it is recent enough to restore the
        folded sections, popped-out windows and open tab)."""
        saved = statefiles.load(self.state_file)
        return saved, statefiles.is_recent(saved.get("saved_at", 0))

    def _start_open(self, key, default):
        if self.recent and key in self.saved.get("open", {}):
            return bool(self.saved["open"][key])
        return default

    def _restore_late(self):
        """Things that need the panels built first: open tab, popped-out windows."""
        if not self.recent:
            self._fresh_start()
            return
        tab = self.saved.get("tab")
        if tab in self.tab_pages:
            try:
                self.tabs.select(self.tab_pages[tab])
            except tk.TclError:
                pass
        for key, geometry in (self.saved.get("popped") or {}).items():
            if key == "scope" or (key in self.section_shown and self.section_shown[key].get()):
                self.pop_out(key, geometry)

    def _collect_state(self):
        w = self.window
        state = {"saved_at": time.time(), "setup": self.setup}
        try:
            zoomed = w.state() == "zoomed"
        except tk.TclError:
            zoomed = False
        state["zoomed"] = zoomed
        if zoomed:
            # Keep the un-maximized size from before, so un-maximizing still works.
            if self.saved.get("geometry"):
                state["geometry"] = self.saved["geometry"]
        else:
            state["geometry"] = w.geometry()
        if self.drawer_shown.get():
            try:
                state["drawer_width"] = w.winfo_width() - self.hpane.sashpos(0)
            except tk.TclError:
                pass
        elif self.saved.get("drawer_width"):
            state["drawer_width"] = self.saved["drawer_width"]
        state["open"] = {k: sec.is_open for k, sec in self.sections.items() if k not in self.popped}
        for k in self.popped:  # back in the drawer it opens as it was before popping out
            state["open"][k] = True
        state["shown"] = {k: v.get() for k, v in self.section_shown.items()}
        panel = self.panels.get("scope")
        if panel is not None and panel.plot_height():
            state["scope_height"] = round(panel.plot_height() / self.scale)  # in 96 dpi pixels
        elif self.saved.get("scope_height"):
            state["scope_height"] = self.saved["scope_height"]
        state["popped"] = {k: w.tk.call("wm", "geometry", self.sections[k]._w) for k in self.popped}
        try:
            current = self.tabs.select()
            state["tab"] = next((n for n, p in self.tab_pages.items() if str(p) == current), None)
        except tk.TclError:
            pass
        return state

    def save_state(self):
        try:
            state = self._collect_state()
            if statefiles.save(self.state_file, state, what="window state"):
                self.saved = state
        except Exception as e:  # never let a state file stop the program or its closing
            logger.warning("could not save window state: %r", e)

    def _autosave(self):
        """Save now and then too, so the state survives a crash."""
        self.save_state()
        self.window.after(STATE_SAVE_EVERY_MS, self._autosave)

    # ----- instruments -----------------------------------------------------
    def _section_renamed(self, sec, old, new):
        """A section's title changed (the scope's Signal): rename its window if popped out."""
        if sec.popped:
            try:
                self.window.tk.call("wm", "title", sec._w, f"{new} — QT3 Microscope {self.setup}")
            except tk.TclError:
                pass

    def _chip_setter(self, key):
        chip = self.chips.get(key)
        return chip.set if chip else None

    def _clear_note(self, key):
        for child in self.sections[key].body.winfo_children():
            child.destroy()

    # Drawer panels: (drawer section, the profile's hardware entry it needs,
    # builder). Scope first: it makes a matplotlib canvas before the laser
    # panel starts loading qick (and IPython) on another thread. Each builder
    # gets the section and the profile's hardware: dict and returns the panel.
    PANELS = (("scope", "scope", "_build_scope"),
              ("laser", "qickdawg", "_build_laser"),
              ("santec", "santec", "_build_santec"),
              ("superk", "superk", "_build_superk"),
              ("power", "power", "_build_power"),
              ("stage", "stage", "_build_stage"),
              ("flippers", "flippers", "_build_flippers"),
              ("snspd", "snspd", "_build_snspd"))

    def _attach_panels(self):
        """Put a working panel in each drawer section the profile has hardware for."""
        hw = self.profile.get("hardware", {}) or {}
        for key, hw_key, builder in self.PANELS:
            if key not in self.sections or hw_key not in hw:
                continue
            try:
                self._clear_note(key)
                self.panels[key] = getattr(self, builder)(self.sections[key], hw)
            except Exception as e:
                self._panel_failed(key, e)
        if getattr(self, "xy_box", None) is not None:
            self.xy_box.piezo_panel = self.panels.get("stage")  # for the joystick chip
        self._attach_scan_tabs(hw)
        self._attach_santec_sweep_tab(hw)
        self._attach_camera_tab(hw)
        self._attach_auto_mirrors()
        self._attach_detector_follow()
        self._attach_snspd_temperature(hw)
        for key, chip in self.chips.items():
            chip.on_click(lambda k=key: self.go_to(k))
        if getattr(self.hub, "joystick", None) is not None:
            self.hub.joystick.launch()  # micrometers by default, or the last owner within 2 h

    # ----- drawer panel builders (see PANELS) --------------------------------
    def _build_scope(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.scope import ScopePanel
        section.on_title = lambda old, new: self._section_renamed(section, old, new)
        panel = ScopePanel(section, self.hub, hw["scope"], set_status=self._chip_setter("counts"),
                           scale=self.scale, photodiodes=self._photodiodes(hw),
                           chip=self.chips.get("counts"))
        if self.saved.get("scope_height"):
            panel.set_plot_height(self.px(self.saved["scope_height"]))
        return panel

    @staticmethod
    def _photodiodes(hw):
        """The profile's photodiodes behind the flip mirrors (power: and
        santec_sweep: detectors with path: set, TQLM: PDA10CS2), once per DAQ
        input, for the scope's Signal and the scans' Detector dropdowns. The
        excitation photodiodes (PDA50B2, PDA100A2) are left out: Power at
        objective already shows them (Kendall, 2026-12-21)."""
        found, seen = [], set()
        for key in ("power", "santec_sweep"):
            sec = hw.get(key) or {}
            for d in sec.get("detectors") or []:
                if not isinstance(d, dict) or not d.get("channel") or not d.get("path"):
                    continue
                where = (sec.get("device", "Dev1"), d["channel"])
                if where in seen:
                    continue
                seen.add(where)
                found.append({"name": d["name"], "label": d.get("label") or d["name"],
                              "device": where[0], "channel": where[1], "path": d.get("path"),
                              "saturation_v": d.get("saturation_v")})
        return found

    def _build_laser(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.laser import LaserPanel
        from qt3utils.hardware.qickdawg.client import QickDawgClient
        q = hw["qickdawg"]
        if not q.get("host"):
            raise ValueError("the profile's qickdawg: entry needs host: (the board's address)")
        client = QickDawgClient(host=q["host"], port=q.get("port", 8888),
                                server_name=q.get("server_name", "myqick"),
                                timeout_s=q.get("timeout_s", 10),
                                laser_settings=hw.get("laser"))
        return LaserPanel(section, self.hub, client, health_check_s=q.get("health_check_s", 30),
                          set_status=self._chip_setter("laser"))

    def _build_santec(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.santec import SantecPanel
        return SantecPanel(section, self.hub, hw["santec"], set_status=self._chip_setter("santec"))

    def _build_superk(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.superk import SuperKPanel
        return SuperKPanel(section, self.hub, hw["superk"], set_status=self._chip_setter("superk"),
                           setup=self.setup)

    def _build_power(self, section, hw):
        # Both setups use qt3power's calibrations (model: qt3power). The older
        # fixed-polynomial panel (panels/power.py) was removed 2026-12-18.
        if hw["power"].get("model", "qt3power") != "qt3power":
            raise RuntimeError(f"unknown power model {hw['power'].get('model')!r}; use model: qt3power")
        from qt3utils.applications.qt3microscope.panels.power_cal import CalibratedPowerPanel
        return CalibratedPowerPanel(section, self.hub, hw["power"], set_status=self._chip_setter("power"),
                                    on_layout=self._place_sash)

    def _build_stage(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.stage import StagePanel
        return StagePanel(section, self.hub, hw["stage"], set_status=self._chip_setter("piezo"),
                          setup=self.setup)

    def _build_flippers(self, section, hw):
        from qt3utils.applications.qt3microscope.panels.flippers import FlippersPanel
        return FlippersPanel(section, self.hub, hw["flippers"], set_status=self._chip_setter("flippers"))

    def _build_snspd(self, section, hw):
        from qt3utils.applications.qt3microscope import counters
        from qt3utils.applications.qt3microscope.panels.snspd import SnspdPanel
        panel = SnspdPanel(section, self.hub, hw["snspd"], scale=self.scale)
        panel.scope = self.panels.get("scope")  # the critical current check needs it stopped
        counters.latch_reset["fn"] = panel.reset_latch  # the latch warning's Reset button
        counters.latch_open_iv["fn"] = panel.open_iv    # its Critical current check… (image scans)
        return panel

    # ----- SNSPD temperature chip (TQLM, 2026-12-18) -------------------------
    def _attach_snspd_temperature(self, hw):
        """Read the SNSPD temperature now and then; the chip shows only above
        2.5 K (yellow) or 5 K (red), and blinks when SNSPD data starts then.
        Never blocks a measurement."""
        cfg = hw.get("snspd_temperature")
        if not cfg:
            return
        try:
            from qt3utils.applications.qt3microscope.snspd_temp import SnspdTemperature
            self.snspd_temp = SnspdTemperature(self.window, self.hub, cfg, self.chips.get("snspd_temp"))
        except Exception:
            logger.exception("SNSPD temperature chip failed to start")
            return
        if self.panels.get("snspd") is not None:  # the SNSPD section shows it too
            self.snspd_temp.listeners.append(self.panels["snspd"].show_temperature)
            self.CHIP_SECTIONS = dict(self.CHIP_SECTIONS, snspd_temp="snspd")
        from qt3utils.applications.qt3microscope import counters
        counters.latch_listeners.append(self.snspd_temp.set_latched)  # "latched" on the same chip

        def note_counting(what, go):
            self.snspd_temp.counting(what)
            go()
        self.hub.on_counting(note_counting)

    # ----- automatic flip mirrors (File > Preferences) ----------------------
    COUNTER_TABS = ("Image scan", "XYZ Optimization", "Line scan")

    def _attach_auto_mirrors(self):
        """Camera tab -> mirrors to the camera; scan tabs, a scan or the scope
        starting -> mirrors to the photon counter. Only when switched on in
        File > Preferences, and only the mirrors the profile lists under
        flippers: auto:, so the excitation choice is kept."""
        fp = self.panels.get("flippers")
        self._auto_ready = False
        if fp is None or not fp.auto_targets:
            return
        detector = (self.profile.get("hardware", {}).get("scope") or {}).get("detector") or "SPCM"
        fp.configure_auto(lambda: self.prefs.get("auto_mirrors", False), detector)
        # The scope, a scan or a sweep about to count: mirrors to the photon counter first.
        self.hub.on_counting(lambda what, go: fp.auto_switch("counter", go))
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self._auto_for_tab(), add="+")
        # Not at launch: the mirrors come back as they were left.
        self.window.after(1500, lambda: setattr(self, "_auto_ready", True))

    def _attach_detector_follow(self):
        """The Image scan and XYZ Optimization Detector and the scope's Signal
        follow the flip mirrors (Kendall, 2026-12-21): mirrors on a
        photodiode's path (e.g. the Laser - Photodiode preset) pick that
        photodiode, mirrors on the photon counter's path pick the counter.
        Other positions (camera, spectrometer, custom) change nothing. Not
        while a scan runs (it moved the mirrors itself)."""
        fp = self.panels.get("flippers")
        engine = getattr(self, "scan_engine", None)
        scope = self.panels.get("scope")
        photodiodes = [p for p in (engine.photodiodes if engine is not None else []) if p.get("path")]
        if fp is None or not photodiodes:
            return
        last = {"path": None}

        def on_path(path):
            if path == last["path"]:
                return
            last["path"] = path
            if path is None:
                return
            if path == "counter":
                pd = None
            else:
                pd = next((p for p in photodiodes if p["path"] == path), None)
                if pd is None:
                    return
            if engine is not None and engine.busy:
                return
            for tab in (getattr(self, "image_tab", None), getattr(self, "line_tab", None)):
                if tab is not None and hasattr(tab, "set_detector"):
                    tab.set_detector(pd)
            if scope is not None and hasattr(scope, "follow_mirrors") and not self.hub.blocked():
                scope.follow_mirrors(pd)

        fp.path_listeners.append(on_path)
        on_path(fp.detector_path())

    def _current_tab_name(self):
        try:
            current = self.tabs.select()
        except tk.TclError:
            return None
        return next((n for n, p in self.tab_pages.items() if str(p) == current), None)

    def _auto_for_tab(self):
        fp = self.panels.get("flippers")
        if fp is None or not getattr(self, "_auto_ready", False) or not self.prefs.get("auto_mirrors"):
            return
        name = self._current_tab_name()
        if name == "Camera":
            engine = getattr(self, "scan_engine", None)
            if engine is not None and engine.busy:
                fp.msg_var.set(f"Mirrors left on the counter: {engine.busy}")
                return
            fp.auto_switch("camera")
        elif name in self.COUNTER_TABS and getattr(self, "scan_engine", None) is not None:
            # The scan tabs' (shared) Detector: the photon counter, or a
            # photodiode's path. XYZ Optimization used to flip to the counter
            # here, which then switched the Detector back to the SNSPD.
            engine = self.scan_engine
            if engine.busy:
                return  # a scan already put the mirrors where it needs them
            fp.auto_switch(engine.mirror_mode(engine.image_detector))
        elif name in self.COUNTER_TABS:
            engine = getattr(self, "scan_engine", None)
            if engine is not None and engine.busy:
                return  # e.g. a photodiode image scan: leave its mirrors alone
            fp.auto_switch("counter")

    def _auto_mirrors_text(self):
        fp = self.panels.get("flippers")
        if fp is None or not fp.auto_targets:
            return None
        names = list(fp.cfg.flipper_names)

        def desc(mode):
            t = fp.auto_targets.get(mode) or {}
            return ", ".join(f"{names[i]} {'up' if v else 'down'}" for i, v in sorted(t.items())) or "nothing"
        return (f"Camera tab: {desc('camera')}. Scan tabs, scans and the scope: {desc('counter')}. "
                "Other mirrors (the excitation choice) are left alone. Not while a scan is running.")

    def _attach_camera_tab(self, hw):
        """Camera tab (qt3camera): live view from the setup's camera."""
        if "Camera" not in self.tab_pages or "camera" not in hw:
            return
        page = self.tab_pages["Camera"]
        try:
            from qt3utils.applications.qt3microscope.panels.camera import CameraTab
            for child in page.winfo_children():
                child.destroy()
            self.camera_tab = CameraTab(page, hw["camera"], setup=self.setup,
                                        stage=self.panels.get("stage"),
                                        set_status=self._chip_setter("camera"),
                                        scale=self.scale, hub=self.hub)
        except Exception as e:
            logger.exception("camera tab failed to start")
            self._tab_failed("Camera", e)
            return
        # Live view pauses while another tab is in front and resumes on return.
        def on_tab(_event=None):
            try:
                shown = self.tabs.select() == str(page)
            except tk.TclError:
                return
            self.camera_tab.set_visible(shown)
        self.tabs.bind("<<NotebookTabChanged>>", on_tab, add="+")
        self.window.after(100, on_tab)

    def _attach_scan_tabs(self, hw):
        """Image scan and XYZ Optimization tabs (formerly qdlscan's image and line
        scans): need the stage piezos and the scope counter. "Line scan" is
        still accepted as the old name of XYZ Optimization in a profile."""
        line_name = "XYZ Optimization" if "XYZ Optimization" in self.tab_pages else "Line scan"
        wanted = [n for n in ("Image scan", line_name) if n in self.tab_pages]
        if not wanted or "scan" not in hw:
            return
        stage = self.panels.get("stage")
        try:
            if stage is None or len(stage.axes) < 3:
                raise RuntimeError("the scan tabs need the Stage (piezos) section with X, Y and Z axes")
            from qt3utils.applications.qt3microscope.panels.scan import ImageScanTab, LineScanTab, ScanEngine
            # Photodiodes behind the flip mirrors (path: set) can read image
            # scans too (Image settings > Detector; TQLM: PDA10CS2).
            self.scan_engine = ScanEngine(self.hub, stage, self.panels.get("scope"),
                                          hw["scan"], hw.get("scope"), photodiodes=self._photodiodes(hw))
        except Exception as e:
            logger.exception("scan tabs failed to start")
            for name in wanted:
                self._tab_failed(name, e)
            return
        for name, cls, key in (("Image scan", ImageScanTab, "image"), (line_name, LineScanTab, "line")):
            if name not in self.tab_pages:
                continue
            try:
                page = self.tab_pages[name]
                for child in page.winfo_children():
                    child.destroy()
                setattr(self, f"{key}_tab", cls(page, self.scan_engine, hw["scan"].get(key), scale=self.scale))
            except Exception as e:
                logger.exception("%s tab failed to start", name)
                self._tab_failed(name, e)
        if hasattr(self, "image_tab") and line_name in self.tab_pages:
            def optimize():
                # XYZ Optimization uses the detector of the image on the left
                # (the newest scan if none is picked), so the peak is found on
                # the same signal (Kendall, 2026-12-21).
                scan = self.image_tab.shown or (self.image_tab.scans[-1] if self.image_tab.scans else None)
                line_tab = getattr(self, "line_tab", None)
                if scan is not None and line_tab is not None:
                    line_tab.set_detector(scan.get("photodiode"))
                self.tabs.select(self.tab_pages[line_name])
            self.image_tab.on_optimize = optimize
        if hasattr(self, "image_tab") and hasattr(self, "line_tab"):
            # One Detector choice for Image scan and XYZ Optimization: changing
            # either changes the other (Kendall, 2026-12-21).
            syncing = [False]

            def follow(tab):
                def fn(pd):
                    if syncing[0]:
                        return
                    syncing[0] = True
                    try:
                        tab.set_detector(pd)
                    finally:
                        syncing[0] = False
                return fn
            self.image_tab.on_detector = follow(self.line_tab)
            self.line_tab.on_detector = follow(self.image_tab)
            self.line_tab.set_detector(self.scan_engine.image_detector)  # start in step

    def _attach_santec_sweep_tab(self, hw):
        """Santec sweep tab (simplified from qt3santec's Sweeps, 2026-12-14): needs
        the Santec drawer panel; the photodiodes are in hardware: santec_sweep:,
        and the SNSPD is the scope's counter (through the scan engine)."""
        name = "Santec sweep"
        if name not in self.tab_pages or "santec_sweep" not in hw:
            return
        try:
            santec = self.panels.get("santec")
            if santec is None:
                raise RuntimeError("the Santec sweep tab needs the Santec drawer section")
            from qt3utils.applications.qt3microscope.panels.santec_sweep import SantecSweepTab
            page = self.tab_pages[name]
            for child in page.winfo_children():
                child.destroy()
            engine = getattr(self, "scan_engine", None)
            self.santec_sweep_tab = SantecSweepTab(page, self.hub, hw["santec_sweep"], santec=santec,
                                                   scope_cfg=hw.get("scope") if engine is not None else None,
                                                   engine=engine, scale=self.scale)
        except Exception as e:
            logger.exception("Santec sweep tab failed to start")
            self._tab_failed(name, e)

    def _tab_failed(self, name, err):
        page = self.tab_pages[name]
        for child in page.winfo_children():
            child.destroy()
        ttk.Label(page, text=f"Could not start this tab: {err}", foreground=C.red,
                  wraplength=self.px(600), justify="left").pack(anchor="nw", padx=20, pady=20)

    def _panel_failed(self, key, err):
        logger.exception("%s panel failed to start", key)
        self._clear_note(key)
        ttk.Label(self.sections[key].body, text=f"Could not start this panel: {err}",
                  foreground=C.red, wraplength=self.px(330), justify="left").pack(anchor="w")

    def quit(self):
        if self.meter is not None:
            self.meter.close()  # saves its place and settings
        self.save_state()
        self.hub.close()
        self.window.destroy()

    # ----- help ------------------------------------------------------------
    def open_user_manual(self):
        """Open the offline copy of the user guide (help/user_manual.html) in the web browser."""
        import pathlib
        import webbrowser
        from tkinter import messagebox
        path = os.path.join(APP_DIR, "help", "user_manual.html")
        if not os.path.exists(path):
            messagebox.showerror("User Manual", f"The manual file is missing:\n{path}", parent=self.window)
            return
        logger.info("Opening the user manual: %s", path)
        try:
            webbrowser.open(pathlib.Path(path).as_uri())
        except Exception as e:
            messagebox.showerror("User Manual", f"Could not open the manual: {e}\nOpen it by hand:\n{path}",
                                 parent=self.window)

    # ----- preferences -----------------------------------------------------
    def open_preferences(self):
        prefs_mod.PreferencesDialog(self.window, prefs_mod.load(), self.profile_path, self._prefs_saved,
                                    scale=self.scale, config_locked=self.config_locked,
                                    auto_mirrors_text=self._auto_mirrors_text())

    def _prefs_saved(self, prefs, restart):
        was_verbose = bool(self.prefs.get("verbose_log", False))
        self.prefs = prefs
        if bool(prefs.get("verbose_log", False)) != was_verbose:
            set_verbose_logging(prefs.get("verbose_log", False))
            if not prefs.get("verbose_log", False):
                logger.info("Verbose logging is off.")
        fp = self.panels.get("flippers")
        if fp is not None:
            fp.preferences_changed()  # white light chip: amber only with automatic mirrors off
        if restart:
            self.restart()
        else:
            self._auto_for_tab()  # switched on: match the tab in front now

    def restart(self):
        """Close everything and start QT3 Microscope again with the same
        command line (the saved preferences are read again on start)."""
        from tkinter import messagebox
        if not messagebox.askokcancel(
                "Restart QT3 Microscope",
                "Restart now? A scan or measurement that is running will stop.", parent=self.window):
            return
        import subprocess
        logger.info("Restarting QT3 Microscope")
        self.save_state()
        self.hub.close()
        env = dict(os.environ, QT3MICROSCOPE_WAIT_PID=str(os.getpid()))
        cmd = [sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
        try:
            subprocess.Popen(cmd, env=env, cwd=os.getcwd())
        except OSError as e:
            messagebox.showerror("Restart failed", f"Could not start again: {e}\nStart it from the shortcut.",
                                 parent=self.window)
        self.window.destroy()

    # ----- bottom ----------------------------------------------------------
    def _build_footer(self):
        """Status bar: the setup name and the newest panel message (the
        panels' own message lines were removed). The profile and log paths are
        in the tooltip; every message is also in the Log."""
        foot = tk.Frame(self.window, bd=1, relief="sunken")
        foot.pack(side="bottom", fill="x", before=self.hpane)
        theme_name = "dark" if C.dark else "light"
        setup = tk.Label(foot, text=self.setup, fg=C.muted, font=("TkDefaultFont", 8, "bold"))
        setup.pack(side="left", padx=(6, 4))
        ToolTip(setup, f"Profile: {self.profile_path}\n{theme_name} theme\nLog: {LOG_PATH}")
        self.status_msg = tk.Label(foot, text="", fg=C.muted, font=("TkDefaultFont", 8), anchor="w")
        self.status_msg.pack(side="left", fill="x", expand=True)
        ToolTip(self.status_msg, lambda: self._status_full or "Messages from the panels show here.")
        self._status_full = ""
        self.hub.on_message(self._show_status)

    def _show_status(self, source, text, level):
        line = f"{time.strftime('%H:%M:%S')}  {source}: {text}"
        self._status_full = line
        short = line if len(line) <= 160 else line[:157] + "..."
        self.status_msg.config(text=short, fg=C.red if level in ("warning", "error") else C.muted)


def parse_args(argv):
    p = argparse.ArgumentParser(description="QT3 Microscope: one window for the microscope.")
    p.add_argument("--setup", choices=["VQLM", "TQLM"], default=None,
                   help=f"Which setup profile to load (default {DEFAULT_SETUP}).")
    p.add_argument("--config", default=None, help="Path to a profile YAML file instead.")
    return p.parse_args(argv)


def enable_sharp_display():
    """
    Tell Windows this program draws at the screen's real resolution.
    Without this, Windows draws the window at 96 dpi and stretches it on
    high-resolution or scaled screens, which makes all text blurry.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        # Its own taskbar button and icon, not grouped with other Python programs.
        # make_desktop_shortcut.ps1 gives the shortcuts the same ID, so Windows
        # shows the taskbar button as "QT3 Microscope" with its icon.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # Windows 8.1 and later
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception as e:
        logger.info("could not turn on sharp display: %r", e)


def _startup_failed(err):
    """With no terminal window, a failure before the main window opens would
    be silent: say so in a message box."""
    logger.exception("QT3 Microscope could not start")
    try:
        from tkinter import messagebox
        root = tk._default_root or tk.Tk()
        root.withdraw()
        messagebox.showerror("QT3 Microscope",
                             f"QT3 Microscope could not start:\n\n{err}\n\n"
                             f"Details are in {console.CONSOLE_LOG}")
        root.destroy()
    except Exception:
        pass


def _wait_for_previous(timeout=15.0):
    """After File > Restart, wait until the old process has exited, so it has
    let go of the hardware (the XY micrometers allow one process at a time)."""
    pid = os.environ.pop("QT3MICROSCOPE_WAIT_PID", "")
    if not pid.isdigit():
        return
    pid = int(pid)
    if sys.platform == "win32":
        import ctypes
        SYNCHRONIZE = 0x00100000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(SYNCHRONIZE, False, pid)
        if h:
            k32.WaitForSingleObject(h, int(timeout * 1000))
            k32.CloseHandle(h)
        return
    end = time.time() + timeout
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.1)


def main(is_root_process=True, argv=None):
    args = parse_args(argv if (argv is not None or is_root_process) else [])
    try:
        if is_root_process:
            _wait_for_previous()
        prefs = prefs_mod.load()
        set_verbose_logging(prefs.get("verbose_log", False))
        setup, path = prefs_mod.resolve_profile(prefs, args.setup, args.config)
        path = profile_path(setup, path)
        try:
            profile = load_profile(path=path)
        except Exception as e:
            if args.config or prefs["profile"] == "shortcut":
                raise
            # A broken profile chosen in Preferences must not lock the program out.
            print(f"WARNING: could not read the profile chosen in Preferences ({path}): {e}. "
                  f"Using the shortcut's profile instead; fix it in File > Preferences.")
            path = profile_path(args.setup)
            profile = load_profile(path=path)
        if is_root_process:
            enable_sharp_display()  # must happen before the Tk window exists
        window = tk.Tk(className="QT3 Microscope") if is_root_process else tk.Toplevel()
        if is_root_process:
            theme.apply(window, prefs["dark"])  # before any widget is built
        MicroscopeWindow(window, profile, path, prefs, config_locked=bool(args.config))
    except Exception as e:
        if not is_root_process:
            raise
        _startup_failed(e)
        sys.exit(1)
    if is_root_process:
        window.mainloop()


if __name__ == "__main__":
    main()
