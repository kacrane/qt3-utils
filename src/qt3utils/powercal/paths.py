"""Optics between the beam sampler and the objective, for qt3power.

The detectors read a sampled beam. The rest of the beam goes through swappable
optics before the objective, so

    power_at_objective = power_seen_by_detector_calibration * T_path(wavelength)

A path is a set of "slots" (e.g. the swappable dichroic). Each slot holds one
optic, or "None". Each detector's beam either reflects off or transmits through
the optic in each slot. T_path is the product over slots of the optic's
reflectance or transmission (as a fraction) at that wavelength.

Optic curves are CSV files in the optics/ folder next to this module, named
<OPTIC>.csv, with columns:
    wavelength_nm,T_unpolarized,R_unpolarized,T_p,R_p,T_s,R_s   (percent)
Drop in another CSV in that format to add an optic, or add one from QT3
Microscope's power panel (the Add... button by the optic): optics added there
are kept on that PC in ~/.qt3utils/qt3power_optics/ (curve CSVs, same format)
and ~/.qt3utils/qt3power_added_optics.json ({slot: [optic, ...]}), so a git
pull never touches them. A curve in optics/ wins over one of the same name there.

The slot layout can be overridden with ~/.qt3utils/qt3power_paths.json, in the
same shape as DEFAULT_PATH_CONFIG.
"""

import copy
import csv
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

from qt3utils.powercal.calibration import band_wavelengths, optics_label

OPTICS_DIR = Path(__file__).parent / "optics"
PATH_CONFIG_PATH = Path.home() / ".qt3utils" / "qt3power_paths.json"
USER_OPTICS_DIR = Path.home() / ".qt3utils" / "qt3power_optics"
ADDED_OPTICS_PATH = Path.home() / ".qt3utils" / "qt3power_added_optics.json"
NO_OPTIC = "None"
POLARIZATIONS = ("unpolarized", "p", "s")

DEFAULT_PATH_CONFIG: dict = {
    # Slot name -> optics that can be installed there, and the default.
    "slots": {
        "Dichroic": {"options": [NO_OPTIC, "DMLP950", "DMLP1180"], "default": "DMLP950"},
    },
    # Per detector: how its beam interacts with each slot ("reflect" or "transmit"),
    # and the polarization used to pick the optic curve.
    "detectors": {
        "PDA100A2": {"modes": {"Dichroic": "reflect"}, "polarization": "unpolarized"},
        "PDA50B2": {"modes": {"Dichroic": "transmit"}, "polarization": "unpolarized"},
    },
}


def load_path_config(path: Path = PATH_CONFIG_PATH) -> dict:
    """DEFAULT_PATH_CONFIG, replaced by the user's file if it exists and parses."""
    path = Path(path).expanduser()
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return copy.deepcopy(DEFAULT_PATH_CONFIG)


def available_optics() -> List[str]:
    return sorted({p.stem for p in OPTICS_DIR.glob("*.csv")} | {p.stem for p in USER_OPTICS_DIR.glob("*.csv")})


def _curve_path(optic: str) -> Optional[Path]:
    for folder in (OPTICS_DIR, USER_OPTICS_DIR):
        path = folder / f"{optic}.csv"
        if path.exists():
            return path
    return None


@lru_cache(maxsize=None)
def _optic_table(optic: str) -> Tuple[np.ndarray, Dict[str, np.ndarray]]:
    csv_path = _curve_path(optic)
    with open(csv_path) as f:
        rows = [r for r in csv.reader(f) if r and not r[0].startswith("#")]
    header, data = rows[0], np.array(rows[1:], dtype=float)
    columns = {name: data[:, i] for i, name in enumerate(header)}
    return columns["wavelength_nm"], columns


def has_curve(optic: str) -> bool:
    return optic != NO_OPTIC and _curve_path(optic) is not None


# -- optics added from the app ------------------------------------------------
OPTIC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")


def load_added_optics(path: Optional[Path] = None) -> Dict[str, List[str]]:
    """{slot: [optic, ...]} added on this PC (empty if none or unreadable)."""
    try:
        with open(Path(path or ADDED_OPTICS_PATH).expanduser()) as f:
            data = json.load(f)
        return {str(k): [str(o) for o in v] for k, v in data.items() if isinstance(v, list)}
    except (OSError, ValueError, AttributeError):
        return {}


def check_optic_name(name: str, existing: List[str]) -> Optional[str]:
    """None if name can be a new optic, else why not."""
    if not OPTIC_NAME.match(name or ""):
        return "Use letters, digits and - _ . + only (up to 40), e.g. FF560-Di01."
    if name.lower() == NO_OPTIC.lower() or name.lower() in (o.lower() for o in existing):
        return f"{name} is already in the list."
    return None


def read_curve_file(path, col2: str = "T", col3: Optional[str] = None) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Read a vendor curve (a CSV or text export) into wavelength_nm, T % and R %.

    Rows that don't start with numbers (titles, headers, notes) are skipped, so
    a Thorlabs sheet saved as CSV, or a Semrock ASCII file, reads as it is.
    Column 1 is the wavelength (nm; µm if every value is under 20). col2 and
    col3 say what columns 2 and 3 are: "T" (transmission), "R" (reflection), or
    None for col3 to ignore it. Fractions (all 1.5 or less) count as 0-1 and are
    turned into percent. A missing T or R is 100 - the other.
    """
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = [p for p in re.split(r"[,;\t ]+", line.strip()) if p]
            nums = []
            for p in parts:
                try:
                    nums.append(float(p))
                except ValueError:
                    break
            if len(nums) >= 2:
                rows.append(nums)
    want = 3 if col3 else 2
    rows = [r[:want] for r in rows if len(r) >= want]
    if len(rows) < 2:
        raise ValueError(f"found fewer than 2 rows with {want} numbers")
    data = np.array(sorted(rows), dtype=float)
    wl = data[:, 0]
    if wl.max() < 20:
        wl = wl * 1000.0
    cols = {}
    for i, kind in ((1, col2), (2, col3)):
        if kind:
            v = data[:, i]
            cols[kind] = v * 100.0 if np.nanmax(np.abs(v)) <= 1.5 else v
    if "T" not in cols and "R" not in cols:
        raise ValueError("say which column is the transmission or the reflection")
    t = cols.get("T", 100.0 - cols.get("R", 0))
    r = cols.get("R", 100.0 - t)
    keep = np.isfinite(wl) & np.isfinite(t) & np.isfinite(r)
    wl, t, r = wl[keep], np.clip(t[keep], 0, 100), np.clip(r[keep], 0, 100)
    wl, first = np.unique(wl, return_index=True)
    if len(wl) < 2:
        raise ValueError("the curve needs at least 2 wavelengths")
    return wl, t[first], r[first]


def add_optic(slot: str, name: str, curve: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]] = None,
              source: str = "", added_path: Optional[Path] = None, optics_dir: Optional[Path] = None) -> None:
    """Add an optic to a slot's choices on this PC, with its curve if there is one."""
    added_path = added_path or ADDED_OPTICS_PATH
    optics_dir = optics_dir or USER_OPTICS_DIR
    if curve is not None:
        wl, t, r = curve
        optics_dir = Path(optics_dir).expanduser()
        optics_dir.mkdir(parents=True, exist_ok=True)
        with open(optics_dir / f"{name}.csv", "w", newline="") as f:
            f.write(f"# {name}, added in QT3 Microscope" + (f" from {source}" if source else "") +
                    ". Unpolarized; the p and s columns repeat it.\n")
            w = csv.writer(f)
            w.writerow(["wavelength_nm", "T_unpolarized", "R_unpolarized", "T_p", "R_p", "T_s", "R_s"])
            for row in zip(wl, t, r):
                x, tt, rr = (float(v) for v in row)
                w.writerow([f"{x:g}", f"{tt:.5g}", f"{rr:.5g}", f"{tt:.5g}", f"{rr:.5g}", f"{tt:.5g}", f"{rr:.5g}"])
        _optic_table.cache_clear()
    added = load_added_optics(added_path)
    if name not in added.setdefault(slot, []):
        added[slot].append(name)
    added_path = Path(added_path).expanduser()
    added_path.parent.mkdir(parents=True, exist_ok=True)
    with open(added_path, "w") as f:
        json.dump(added, f, indent=2)


def optic_fraction(optic: str, mode: str, polarization: str, wavelength_nm: float) -> float:
    """Fraction (0-1) of light reflected or transmitted by the optic.

    An optic with no curve file counts as 1 (calibrate with it installed instead)."""
    if optic == NO_OPTIC or not has_curve(optic):
        return 1.0
    if mode not in ("reflect", "transmit"):
        raise ValueError(f"mode must be 'reflect' or 'transmit', not {mode!r}")
    wl, columns = _optic_table(optic)
    key = ("R_" if mode == "reflect" else "T_") + polarization
    return float(np.clip(np.interp(wavelength_nm, wl, columns[key]) / 100.0, 0.0, 1.0))


def optic_range(optic: str) -> Optional[Tuple[float, float]]:
    if optic == NO_OPTIC or not has_curve(optic):
        return None
    wl, _ = _optic_table(optic)
    return float(wl[0]), float(wl[-1])


class PathModel:
    """Path transmission per detector, given which optic is in each slot."""

    def __init__(self, config: Optional[dict] = None) -> None:
        # A copy: added optics extend the options, and DEFAULT_PATH_CONFIG must stay as it is.
        self.config = copy.deepcopy(config) if config is not None else load_path_config()
        for slot, names in load_added_optics().items():
            spec = self.config.get("slots", {}).get(slot)
            if spec is not None:
                spec["options"] = list(spec["options"]) + [n for n in names if n not in spec["options"]]
        self.installed: Dict[str, str] = {
            slot: spec.get("default", NO_OPTIC) for slot, spec in self.config["slots"].items()
        }

    @property
    def slots(self) -> Dict[str, dict]:
        return self.config["slots"]

    def add_option(self, slot: str, optic: str) -> None:
        """Offer a new optic in a slot (add_optic saves it for next time)."""
        options = self.slots[slot]["options"]
        if optic not in options:
            options.append(optic)
        self.__dict__.pop("_transmission_cache", None)

    def set_installed(self, installed: Dict[str, str]) -> None:
        """Apply saved slot choices, ignoring slots or optics no longer configured."""
        for slot, optic in installed.items():
            if slot in self.slots and optic in self.slots[slot]["options"]:
                self.installed[slot] = optic

    def _detector_spec(self, detector: str) -> dict:
        return self.config["detectors"].get(detector, {"modes": {}, "polarization": "unpolarized"})

    def transmission(
        self,
        detector: str,
        wavelength_nm: float,
        installed: Optional[Dict[str, str]] = None,
        linewidth_nm: float = 0.0,
    ) -> float:
        """T_path for this detector, averaged over a flat-top band of linewidth_nm.

        installed defaults to the current slot choices.
        """
        installed = self.installed if installed is None else installed
        # Pure in its inputs, and the calibration fits ask for the same points over and over
        # (hundreds of points per refresh after a sweep), so remember the answers.
        key = (detector, float(wavelength_nm), tuple(sorted(installed.items())), float(linewidth_nm))
        cache = self.__dict__.setdefault("_transmission_cache", {})
        hit = cache.get(key)
        if hit is not None:
            return hit
        if len(cache) > 50000:
            cache.clear()
        cache[key] = value = self._transmission(detector, wavelength_nm, installed, linewidth_nm)
        return value

    def _transmission(self, detector: str, wavelength_nm: float, installed: Dict[str, str],
                      linewidth_nm: float) -> float:
        spec = self._detector_spec(detector)
        pol = spec.get("polarization", "unpolarized")
        totals = []
        for wl in band_wavelengths(wavelength_nm, linewidth_nm):
            t = 1.0
            for slot, mode in spec.get("modes", {}).items():
                optic = installed.get(slot, NO_OPTIC)
                t *= optic_fraction(optic, mode, pol, wl)
            totals.append(t)
        return float(np.mean(totals))

    def describe(
        self,
        detector: str,
        wavelength_nm: float,
        installed: Optional[Dict[str, str]] = None,
        linewidth_nm: float = 0.0,
    ) -> List[str]:
        """One line per slot for tooltips, e.g. 'Dichroic: DMLP950 reflect (unpolarized) 97.1%'."""
        installed = self.installed if installed is None else installed
        spec = self._detector_spec(detector)
        pol = spec.get("polarization", "unpolarized")
        lines = []
        for slot, mode in spec.get("modes", {}).items():
            optic = installed.get(slot, NO_OPTIC)
            if optic == NO_OPTIC:
                lines.append(f"{slot}: none")
                continue
            if not has_curve(optic):
                lines.append(f"{slot}: {optic} {mode} (no curve file, counted as 100%)")
                continue
            frac = float(np.mean([optic_fraction(optic, mode, pol, w) for w in band_wavelengths(wavelength_nm, linewidth_nm)]))
            lines.append(f"{slot}: {optic} {mode} ({pol}) {frac * 100:.1f}%")
        return lines

    def label(self, installed: Optional[Dict[str, str]] = None) -> str:
        installed = self.installed if installed is None else installed
        return optics_label(installed)
