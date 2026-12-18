"""
Where the Save dialogs (Save scan, Save pinned, the plot toolbars, the
scope's Save) open.

They open in the folder the last save went to, remembered across restarts
in ~/.qt3utils/qt3microscope_save_dir.json. Before the first save, or when
that folder is gone, they open on the M drive (the host-m mhome share),
and on the home folder when the M drive isn't reachable.
"""

import os

from qt3utils.applications.qt3microscope import statefiles

STATE_FILE = "qt3microscope_save_dir.json"
DEFAULT_DIRS = ["M:\\", r"\\host-m.coral.uw.edu\mhome"]


def _isdir(path):
    try:
        return bool(path) and os.path.isdir(path)
    except OSError:
        return False


def reachable(path):
    """True when the drive or share that holds path is there (the folder itself may not exist yet)."""
    if not path:
        return False
    parent = os.path.dirname(os.path.normpath(path))
    try:
        return os.path.isdir(path) or (bool(parent) and os.path.isdir(parent))
    except OSError:
        return False


def local_dir(name):
    """~/Documents/<name> (or ~/<name> without a Documents folder)."""
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    return os.path.join(docs if os.path.isdir(docs) else os.path.expanduser("~"), name)


def first_reachable(candidates, fallback):
    """(first reachable folder in candidates, True), or (fallback, False).

    The automatic save folders (camera snapshots, Santec sweeps) list the M
    drive first and fall back to a local folder when it isn't reachable."""
    for path in candidates or []:
        if reachable(path):
            return path, True
    return fallback, False


def last_dir():
    folder = statefiles.load(STATE_FILE).get("folder")
    return folder if _isdir(folder) else None


def initial_dir():
    """The folder a Save dialog should open in."""
    folder = last_dir()
    if folder:
        return folder
    for d in DEFAULT_DIRS:
        if _isdir(d):
            return d
    return os.path.expanduser("~")


def remember(folder):
    """Call after a save, with the folder the user chose."""
    if not folder:
        return
    statefiles.save(STATE_FILE, {"folder": os.path.abspath(folder)}, indent=None, what="save folder")
