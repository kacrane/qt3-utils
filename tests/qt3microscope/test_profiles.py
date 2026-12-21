"""The setup profiles (config_files/TQLM.yaml, VQLM.yaml) match the code.

Reads main.py's PANELS table and the chip keys the code fills without
importing the window (no Tk needed)."""
import ast
import glob
import os
import re
import unittest

import _paths

HAVE = _paths.have("yaml")
if HAVE:
    import yaml

KNOWN_TABS = {"Camera", "Image scan", "XYZ Optimization", "Line scan", "Santec sweep"}


def profiles():
    out = {}
    for path in sorted(glob.glob(os.path.join(_paths.APP, "config_files", "*.yaml"))):
        with open(path, encoding="utf-8") as f:
            out[os.path.basename(path)] = yaml.safe_load(f)["QT3MICROSCOPE"]
    return out


def panels_table():
    """{drawer key: hardware key} from MicroscopeWindow.PANELS in main.py."""
    with open(os.path.join(_paths.APP, "main.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "PANELS" for t in node.targets):
            return {k: hw for k, hw, _builder in ast.literal_eval(node.value)}
    raise AssertionError("PANELS not found in main.py")


def chip_keys_in_code():
    keys = set()
    for path in glob.glob(os.path.join(_paths.APP, "**", "*.py"), recursive=True):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        keys |= set(re.findall(r'_chip_setter\("(\w+)"\)', text))
        keys |= set(re.findall(r'chips(?:\.get\(|\[)"(\w+)"', text))
        keys |= set(re.findall(r'chip_key == "(\w+)"', text))
    return keys


@unittest.skipUnless(HAVE, "needs PyYAML")
class Profiles(unittest.TestCase):
    def test_both_setups_present(self):
        self.assertTrue({"TQLM.yaml", "VQLM.yaml"} <= set(profiles()))

    def test_setup_name_matches_file(self):
        for name, p in profiles().items():
            self.assertEqual(p.get("setup"), name[:-5], name)

    def test_drawer_sections_have_panels(self):
        table = panels_table()
        for name, p in profiles().items():
            hw = p.get("hardware") or {}
            for sec in p.get("drawer") or []:
                if sec.get("note"):  # a placeholder that says which later step fills it in
                    continue
                with self.subTest(profile=name, section=sec["key"]):
                    self.assertIn(sec["key"], table, "no builder in main.py PANELS")
                    self.assertIn(table[sec["key"]], hw, f"needs hardware: {table[sec['key']]}:")

    def test_tabs_known(self):
        for name, p in profiles().items():
            for tab in p.get("measurements") or []:
                with self.subTest(profile=name, tab=tab):
                    self.assertIn(tab, KNOWN_TABS)

    def test_status_chips_are_filled_by_code(self):
        used = chip_keys_in_code()
        for name, p in profiles().items():
            for chip in p.get("status") or []:
                with self.subTest(profile=name, chip=chip["key"]):
                    self.assertIn(chip["key"], used, "no code sets this chip (typo?)")

    def test_power_model(self):
        for name, p in profiles().items():
            power = (p.get("hardware") or {}).get("power")
            if power:
                self.assertEqual(power.get("model", "qt3power"), "qt3power", name)

    @unittest.skipUnless(_paths.have("tkinter"), "needs tkinter")
    def test_scope_photodiodes(self):
        """The scope's Signal and the scans' Detector dropdowns: every photodiode
        behind the flip mirrors (path: set) once, with a unique label. The
        excitation photodiodes are left out (Power at objective shows them)."""
        from qt3utils.applications.qt3microscope.main import MicroscopeWindow
        for name, p in profiles().items():
            pds = MicroscopeWindow._photodiodes(p.get("hardware") or {})
            if name.startswith("TQLM"):
                self.assertEqual([d["name"] for d in pds], ["PDA10CS2"], name)
            self.assertTrue(all(d["path"] for d in pds), name)
            self.assertEqual(len({d["label"] for d in pds}), len(pds), name)
            self.assertEqual(len({(d["device"], d["channel"]) for d in pds}), len(pds), name)


if __name__ == "__main__":
    unittest.main()
