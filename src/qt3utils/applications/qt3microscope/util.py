"""Small helpers shared by several QT3 Microscope panels."""


def mmss(seconds):
    """A duration as m:ss, or h:mm:ss from an hour up (time left on scans and sweeps)."""
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def qt3utils_version():
    """Version for file metadata; a copied (not installed) qt3utils may not have one."""
    try:
        import qt3utils
        return str(getattr(qt3utils, "__version__"))
    except Exception:
        pass
    try:
        from importlib.metadata import version
        return version("qt3utils")
    except Exception:
        return "unknown"
