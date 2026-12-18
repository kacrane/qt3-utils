"""
Moved to qt3utils.powercal.calibration (2026-12-18), so QT3 Microscope no longer depends on
the standalone apps. This old name still works: it is the same module.
"""
import sys

from qt3utils.powercal import calibration as _moved

sys.modules[__name__] = _moved
