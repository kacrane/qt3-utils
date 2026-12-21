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

counts_shape() works for both shapes of the counts curve: a weak signal
that rises to a plateau, and a strong one that rises roughly exponentially
right up to the switch with no plateau (Kendall 2026-12-21, driver manual).
It gives the onset (where counts first rise 5 % of the way from the dark
level to the top) and whether there is a plateau, so the half-plateau line
is drawn only when it means something. The tab's Zoom button uses the onset
and the critical current for the x range.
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


ONSET_FRAC = 0.05
PLATEAU_FRAC = 0.9


def _smooth(ys, k=5):
    h = k // 2
    return [_median(ys[max(0, i - h):i + h + 1]) for i in range(len(ys))]


def _first_above(xs, ys, thr):
    for i in range(len(ys)):
        if all(y > thr for y in ys[i:i + SETTLE]):
            return xs[i]
    return None


def counts_shape(ic_points, below=None):
    """{'onset': µA or None, 'plateau': bool, 'x90': µA or None} for the counts
    below `below` (the critical current)."""
    out = {"onset": None, "plateau": False, "x90": None}
    xs, ys = _sorted(ic_points or [])
    if below is not None:
        keep = [(x, y) for x, y in zip(xs, ys) if x < below]
        xs, ys = [k[0] for k in keep], [k[1] for k in keep]
    if len(xs) < 8:
        return out
    sm = _smooth(ys)
    head = sm[:max(3, len(sm) // 10)]
    base = _median(head)
    noise = 1.4826 * _median([abs(y - base) for y in head])
    level = sorted(sm)[int(0.9 * (len(sm) - 1))]  # the top, ignoring a spike just before the switch
    if level - base <= 0:
        return out
    out["onset"] = _first_above(xs, sm, base + max(ONSET_FRAC * (level - base), 4.0 * noise))
    x90 = _first_above(xs, sm, base + PLATEAU_FRAC * (level - base))
    out["x90"] = x90
    if out["onset"] is not None and x90 is not None:
        end = xs[-1]
        out["plateau"] = (end - x90) >= 0.3 * (end - out["onset"])
    return out


def zoom_range(fit, shape, data_lo=None, data_hi=None, margin=0.15):
    """x limits from the onset to the critical current (or the scan's end), with a margin."""
    lo = shape.get("onset")
    hi = fit.get("ic") if fit.get("ic") is not None else fit.get("max_bias")
    if lo is None or hi is None or hi <= lo:
        return None
    w = hi - lo
    lo, hi = lo - margin * w, hi + margin * w
    if data_lo is not None:
        lo = max(lo, data_lo)
    if data_hi is not None:
        hi = min(hi, data_hi)
    return (lo, hi) if hi > lo else None


SUGGEST_TOP = 0.95     # stay this far below Ic, so noise or a little light does not latch it
SUGGEST_LOW_NO_PLATEAU = 0.85


def suggested_range(fit, shape, step=0.05):
    """(low, high) µA of the suggested operating bias, or None without a switch.
    High is 95 % of Ic. Low is where the counts reach 90 % of their plateau
    (full efficiency) when there is a plateau before that, else 85 % of Ic
    (a strong signal that rises right up to the switch)."""
    ic = fit.get("ic")
    if ic is None:
        return None
    hi = SUGGEST_TOP * ic
    x90 = shape.get("x90")
    lo = x90 if shape.get("plateau") and x90 is not None and x90 < hi else SUGGEST_LOW_NO_PLATEAU * ic
    lo, hi = round(round(lo / step) * step, 3), round(round(hi / step) * step, 3)
    return (lo, hi) if hi > lo else None
