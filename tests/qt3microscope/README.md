# QT3 Microscope tests

Automatic checks that run without lab hardware. From the repository folder:

```
python3 -m unittest discover -s tests/qt3microscope -v
```

On a lab PC use that PC's Python (see the project notes) in place of `python3`.

- Tests that need numpy, scipy, PyYAML or tkinter are skipped (not failed) when
  that package is missing.
- `test_startup.py` opens QT3 Microscope with each setup profile for a few
  seconds in a separate process, with a throwaway home folder, so your own
  remembered settings are never touched. It needs a screen; set
  `QT3_SKIP_GUI_TESTS=1` to skip it.
