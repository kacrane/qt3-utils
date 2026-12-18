"""Puts the repository's src folder first on sys.path, so the tests use this
checkout's qt3utils (it is copied, not installed, on the lab PCs)."""
import importlib.util
import os
import sys

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
if SRC not in sys.path:
    sys.path.insert(0, SRC)
APP = os.path.join(SRC, "qt3utils", "applications", "qt3microscope")


def have(*modules):
    """True when every module can be imported (numpy, scipy, yaml, tkinter, ...)."""
    return all(importlib.util.find_spec(m) is not None for m in modules)
