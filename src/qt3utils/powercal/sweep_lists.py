"""Wavelength and number lists typed in the power calibration sweeps ("500-750:25, 800")."""

from typing import List


def parse_wavelength_list(text: str) -> List[float]:
    """'500-750:25, 800, 980' -> [500, 525, ..., 750, 800, 980]. Ranges include both ends."""
    out: List[float] = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part[1:]:
            rng, _, step = part.partition(":")
            a, b = (float(x) for x in rng.split("-", 1))
            step_f = float(step) if step else 25.0
            if step_f <= 0 or b < a:
                raise ValueError(f"bad range '{part}'")
            n = int(round((b - a) / step_f))
            out.extend(a + i * step_f for i in range(n + 1))
            if abs(out[-1] - b) > 1e-6 and out[-1] < b:
                out.append(b)
        else:
            out.append(float(part))
    if not out:
        raise ValueError("no wavelengths")
    return out


def parse_number_list(text: str) -> List[float]:
    vals = [float(x) for x in text.replace(";", ",").split(",") if x.strip()]
    if not vals or any(v <= 0 for v in vals):
        raise ValueError("give one or more positive numbers")
    return vals
