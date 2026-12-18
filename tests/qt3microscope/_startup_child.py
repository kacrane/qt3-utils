"""Run by test_startup.py in its own process (HOME is a throwaway folder):
open QT3 Microscope with one profile, let it settle, save and quit."""
import sys

import _paths  # noqa: F401
import tkinter as tk

from qt3utils.applications.qt3microscope import main as m

setup = sys.argv[1]
root = tk.Tk()
m.theme.apply(root, False)
win = m.MicroscopeWindow(root, m.load_profile(setup))


def done():
    print("PANELS", " ".join(sorted(win.panels)))
    print("FAILED", " ".join(sorted(k for k, sec in win.sections.items()
                                    if any("Could not start" in str(w.cget("text"))
                                           for w in sec.body.winfo_children() if w.winfo_class() == "TLabel"))))
    win.quit()


root.after(4000, done)
root.mainloop()
