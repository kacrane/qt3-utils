"""
Remembered settings for QT3 Microscope: small JSON files in ~/.qt3utils.

Every panel that remembers something (window layout, piezo positions,
Santec wavelength, camera exposure, ...) reads and writes its file through
here, so all of them write safely (to a temporary file, then renamed, so a
crash mid-write never leaves a half-written file) and share one "reopened
recently" rule.
"""

import json
import logging
import os
import time

logger = logging.getLogger(__name__)

STATE_DIR = os.path.join(os.path.expanduser("~"), ".qt3utils")

# Folded sections, popped-out windows, the open tab, piezo positions and the
# joystick owner come back only if the program reopens within this time.
RESTORE_WITHIN_S = 2 * 3600


def path(name):
    """Full path of a state file (a bare file name is put in STATE_DIR)."""
    return os.path.join(STATE_DIR, name)


def load(name):
    """The saved dict, or {} if the file is missing, unreadable or not a dict."""
    try:
        with open(path(name), "r", encoding="utf-8") as f:  # Windows would read it as cp1252
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(name, data, indent=1, what=None):
    """Write data safely. Returns False (and logs a warning) if it couldn't."""
    full = path(name)
    tmp = full + ".tmp"
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent)
        os.replace(tmp, full)
        return True
    except (OSError, TypeError, ValueError) as e:
        logger.warning("could not save %s: %r", what or os.path.basename(full), e)
        try:
            os.remove(tmp)  # the old file, if any, is left as it was
        except OSError:
            pass
        return False


def update(name, values, indent=1, what=None):
    """Merge values into the saved dict and write it."""
    data = load(name)
    data.update(values)
    return save(name, data, indent=indent, what=what)


def is_recent(timestamp, within=RESTORE_WITHIN_S):
    """True if timestamp (time.time() seconds) is no more than `within` ago."""
    try:
        return 0 <= time.time() - float(timestamp) <= within
    except (TypeError, ValueError):
        return False
