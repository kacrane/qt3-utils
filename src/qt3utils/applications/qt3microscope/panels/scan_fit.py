"""
Scan range and peak fitting for the Image scan and XYZ Optimization tabs.

Pure math (numpy and scipy, no Tk), kept apart from panels/scan.py so it can
be tested without a window or hardware (tests/qt3microscope/test_scan_fit.py).
"""

import logging

import numpy as np

logger = logging.getLogger("qt3utils.applications.qt3microscope.panels.scan")  # same Log name as before


def centered_range(center, span, lo, hi):
    """(min, max, center) of a scan of width span around center, shifted to stay in [lo, hi] (as qdlscan)."""
    mn, mx = center - span / 2, center + span / 2
    if mn < lo:
        shift = lo - mn
        mn, mx, center = mn + shift, mx + shift, center + shift
    if mx > hi:
        shift = hi - mx
        mn, mx, center = mn + shift, mx + shift, center + shift
    return mn, mx, center


def _smooth(ys):
    """Light [1, 2, 1] smoothing, edges kept, so single-pixel noise does not look like a peak."""
    if len(ys) < 3:
        return ys.copy()
    sm = ys.copy()
    sm[1:-1] = 0.25 * ys[:-2] + 0.5 * ys[1:-1] + 0.25 * ys[2:]
    return sm


def peak_window(xs, ys):
    """Pick the highest peak and the part of the scan that belongs to it.

    Returns (i0, i1, i_peak, n_peaks): the fit uses points i0..i1 (inclusive).
    Peaks are local maxima of the lightly smoothed data that stand out from
    the dips beside them by more than the noise (and by 10% of the scan's
    full swing). With two or more peaks, the window around the highest one
    ends at the lowest point between it and each neighboring peak, so the
    other peak no longer pulls the fit toward the middle. With one peak the
    window is the whole scan, as before."""
    n = len(ys)
    sm = _smooth(ys)
    top = int(np.argmax(sm))
    if n < 5:
        return 0, n - 1, top, 1
    from scipy.signal import find_peaks
    d2 = np.diff(ys, 2)
    noise = 1.4826 * float(np.median(np.abs(d2 - np.median(d2)))) / np.sqrt(6)  # per-pixel noise, robust
    swing = float(sm.max() - sm.min())
    prominence = max(5 * noise, 0.1 * swing, 1e-12)
    # Pad with the lowest value so a peak at either end of the scan still counts.
    padded = np.concatenate(([sm.min()], sm, [sm.min()]))
    peaks, _ = find_peaks(padded, prominence=prominence)
    peaks = [int(p) - 1 for p in peaks]
    if not peaks:
        return 0, n - 1, top, 0
    best = max(peaks, key=lambda p: sm[p])
    left = [p for p in peaks if p < best]
    right = [p for p in peaks if p > best]
    i0 = left[-1] + int(np.argmin(sm[left[-1]:best + 1])) if left else 0
    i1 = best + int(np.argmin(sm[best:right[0] + 1])) if right else n - 1
    return i0, i1, best, len(peaks)


def _g1(x, a, x0, sigma, c):
    return a * np.exp(-(x - x0) ** 2 / (2 * sigma ** 2)) + c


def _g2(x, a1, x1, s1, a2, x2, s2, c):
    return _g1(x, a1, x1, s1, 0.0) + _g1(x, a2, x2, s2, 0.0) + c


# A second Gaussian is used only when it fits this much better than one
# (F statistic for the 3 extra parameters), so noise on a single peak does
# not split it in two.
TWO_PEAK_F = 10.0


def gaussian_peak(xs, ys, start, lo, hi, info=None):
    """qdlscan's Gaussian optimization, made to go to the higher of two peaks.

    Returns (center, fitted).
    1. peak_window: when the scan shows separate peaks (a real dip between
       them), only the part around the highest one is fitted.
    2. In that part, one Gaussian and the sum of two Gaussians are both
       fitted. Two are kept only when they fit clearly better (TWO_PEAK_F),
       which is what two overlapping peaks with no dip between them look like.
    3. The result is where the kept curve is highest: the center of one
       Gaussian, or the top of the taller of two overlapping ones, instead of
       the point between them that a single Gaussian settles on.
    If nothing fits, the top of the highest peak is used when several were
    found, and start otherwise (as qdlscan). info (a dict), if given, gets
    the fitted window, the number of peaks, and the fitted curve."""
    from scipy.optimize import curve_fit

    xs, ys = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    ok = np.isfinite(ys)
    xs, ys = xs[ok], ys[ok]
    if len(ys) == 0:
        return start, False
    if xs[0] > xs[-1]:
        xs, ys = xs[::-1], ys[::-1]
    i0, i1, ip, n_peaks = peak_window(xs, ys)
    whole = i0 == 0 and i1 == len(ys) - 1
    wlo, whi = float(xs[i0]), float(xs[i1])
    if info is not None:
        info.update(window=(wlo, whi), n_peaks=n_peaks, whole=whole, overlapping=False, curve=None)
    wx, wy = xs[i0:i1 + 1], ys[i0:i1 + 1]
    clo, chi = max(lo, wlo), min(hi, whi)
    width = max(whi - wlo, 0.5)
    fit1 = None
    if len(wy) >= 4 and chi > clo:
        i = int(np.argmax(_smooth(wy)))
        base = max(float(np.min(wy)), 0.0)
        p0 = [max(wy[i] - base, 101.0), float(np.clip(wx[i], clo, chi)), 0.300, base]
        try:
            p, _ = curve_fit(_g1, wx, wy, p0=p0, bounds=[[100, clo, 0.250, 0], [np.inf, chi, np.inf, np.inf]])
            fit1 = p
        except Exception as e:
            logger.info("Failed to find maximum: %s", e)
    if fit1 is not None:
        rss1 = float(np.sum((wy - _g1(wx, *fit1)) ** 2))
        best, rss2 = None, np.inf
        n = len(wy)
        # Skip the two-Gaussian fit when one Gaussian already fits to within
        # the noise (the usual single peak): that keeps Optimize as fast as before.
        d2 = np.diff(wy, 2)
        noise2 = (1.4826 * float(np.median(np.abs(d2 - np.median(d2))))) ** 2 / 6 if n >= 5 else 0.0
        misfit = noise2 <= 0 or rss1 / max(n - 4, 1) > 2.0 * noise2
        if n >= 10 and misfit:
            a, x0, sg, c = fit1
            resid = wy - _g1(wx, *fit1)
            xr = float(wx[int(np.argmax(_smooth(resid)))])
            starts = [(x0 - k * sg, x0 + k * sg) for k in (0.5, 1.0)] + [(x0, xr)]
            lb = [0, clo, 0.250, 0, clo, 0.250, 0]
            ub = [np.inf, chi, width, np.inf, chi, width, np.inf]
            for xa, xb in starts:
                q0 = [a / 2, float(np.clip(xa, clo, chi)), max(sg / 2, 0.26), a / 2,
                      float(np.clip(xb, clo, chi)), max(sg / 2, 0.26), c]
                try:
                    q, _ = curve_fit(_g2, wx, wy, p0=q0, bounds=[lb, ub], maxfev=1000)
                except Exception:
                    continue
                r = float(np.sum((wy - _g2(wx, *q)) ** 2))
                if r < rss2:
                    best, rss2 = q, r
        F = ((rss1 - rss2) / 3) / (rss2 / (n - 7)) if best is not None and rss2 > 0 else 0.0
        two = best is not None and F > TWO_PEAK_F and min(best[0], best[3]) > 0.1 * max(best[0], best[3]) \
            and abs(best[1] - best[4]) > 0.5 * min(best[2], best[5])
        fine = np.linspace(clo, chi, 2001)
        if two:
            model = _g2(fine, *best)
            center = float(fine[int(np.argmax(model))])
            logger.info("Two overlapping peaks (F %.1f): %.3f (%.0f cts/s) and %.3f (%.0f cts/s); going to %.3f",
                        F, best[1], best[0], best[4], best[3], center)
        else:
            model = _g1(fine, *fit1)
            center = float(fit1[1])
        if info is not None:
            info.update(overlapping=bool(two), curve=(fine, model))
        return center, True
    if whole:  # one peak (or none) and no fit: stay put, as qdlscan
        return start, False
    # Several peaks: top of a parabola through the highest smoothed point and its neighbors.
    sm = _smooth(ys)
    if 0 < ip < len(ys) - 1:
        y0, y1, y2 = sm[ip - 1], sm[ip], sm[ip + 1]
        den = y0 - 2 * y1 + y2
        off = 0.5 * (y0 - y2) / den if den < 0 else 0.0
        logger.info("Using the top of the highest peak instead of a fit.")
        return float(np.clip(xs[ip] + off * (xs[ip + 1] - xs[ip]), lo, hi)), False
    return float(np.clip(xs[ip], lo, hi)), False
