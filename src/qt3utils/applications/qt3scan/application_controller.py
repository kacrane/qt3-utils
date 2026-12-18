"""
Moved to qt3utils.scanning.scan_controller (2026-12-18), so QT3 Microscope no longer depends on
the standalone apps. This old name still works: it is the same module.
"""
import sys

from qt3utils.scanning import scan_controller as _moved

sys.modules[__name__] = _moved
