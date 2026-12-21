"""
Critical current from an SNSPD IV scan (Critical current tab), pure math.

The critical (switching) current is where the detector stops being
superconducting: the monitor voltage jumps up and the counts drop to 0. It
is taken between the last point that is still superconducting and the first
that is not, so it is good to half a scan step.

  - IV (monitor voltage): baseline and noise from the first 30 % of the
    scan; the switch is the first point more than max(0.05 V, 20 x noise)
    above the baseline that stays there for 3 points.
  - Counts (used when the voltage shows no switch): after the counts have
    reached their plateau, the first point below 5 % of it that stays there.

counts_half_max() fits a logistic step to the counts below the critical
current: the bias at half the plateau (where the detection efficiency
curve turns over).
"""

import math

SWITCH_MIN_V = 0.05
SWITCH_NOISE_X = 20.0
SETTLE = 3


def _sorted(points):
    pts = sorted((float(x), float(y)) for x, y in points
                 if math.isfinite(float(x)) and math.isfinite(float(y)))
    return [p[0] for p in pts], [p[1] for p in pts]


def _median(v):
    s = sorted(v)
    n = len(s)
    return 0.0 if n == 0 else (s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2]))


def _from_iv(xs, ys):
    n = len(xs)
    if n < 6:
        return None
    head = ys[:max(3, int(0.3 * n))]
    base = _median(head)
    noise = 1.4826 * _median([abs(y - base) for y in head])
    thr = base + max(SWITCH_MIN_V, SWITCH_NOISE_X * noise)
    for i in range(1, n):
        if ys[i] > thr and all(y > thr for y in ys[i:i + SETTLE]):
            return i
    return None


def _from_counts(xs, ys):
    n = len(xs)
    if n < 6:
        return None
    top = max(ys)
    if top <= 0:
        return None
    peak = ys.index(top)
    plateau = _median([y for y in ys[:peak + 1] if y >= 0.5 * top]) or top
    for i in range(peak + 1, n):
        if all(y < 0.05 * plateau for y in ys[i:i + SETTLE]):
            return i
    return None


def critical_current(iv, ic):
    """{'ic': µA or None, 'err': half step µA, 'how': 'voltage'|'counts'|None,
    'max_bias': highest bias scanned}. ic is None when the scan never switched."""
    out = {"ic": None, "err": None, "how": None, "max_bias": None}
    for pts, finder, how in ((iv, _from_iv, "voltage"), (ic, _from_counts, "counts")):
        xs, ys = _sorted(pts or [])
        if xs:
            out["max_bias"] = max(out["max_bias"] or xs[-1], xs[-1])
        i = finder(xs, ys) if xs else None
        if i is not None:
            out.update(ic=0.5 * (xs[i - 1] + xs[i]), err=0.5 * abs(xs[i] - xs[i - 1]), how=how)
            return out
    return out


def counts_half_max(ic_points, below=None):
    """Bias (µA) where a logistic fit of the counts reaches half its plateau,
    using only points below `below` (the critical current). None if it can't fit."""
    xs, ys = _sorted(ic_points or [])
    if below is not None:
        keep = [(x, y) for x, y in zip(xs, ys) if x < below]
        xs, ys = [k[0] for k in keep], [k[1] for k in keep]
    if len(xs) < 8 or max(ys) <= 0:
        return None
    try:
        import numpy as np
        from scipy.optimize import curve_fit
    except ImportError:
        return None
    x, y = np.asarray(xs), np.asarray(ys)
    top = float(np.percentile(y, 95))
    x0 = float(x[np.argmin(abs(y - 0.5 * top))])

    def f(x, a, x0, w):
        return a / (1.0 + np.exp(-(x - x0) / w))
    try:
        (a, x0, w), _ = curve_fit(f, x, y, p0=(top, x0, max(0.2, 0.05 * (x[-1] - x[0]))), maxfev=5000)
    except Exception:
        return None
    if not (x[0] <= x0 <= x[-1]) or a <= 0 or w <= 0:
        return None
    return float(x0)
