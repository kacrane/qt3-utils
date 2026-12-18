"""Small shared helpers: util, statefiles, savedir, counters, hub events."""
import os
import tempfile
import time
import unittest
from unittest import mock

import _paths

from qt3utils.applications.qt3microscope import counters, savedir, statefiles
from qt3utils.applications.qt3microscope.util import mmss


class TempStateDir(unittest.TestCase):
    """Points the remembered-settings folder at a throwaway folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(statefiles, "STATE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)


class Util(unittest.TestCase):
    def test_mmss(self):
        self.assertEqual(mmss(0), "0:00")
        self.assertEqual(mmss(59.6), "1:00")
        self.assertEqual(mmss(3725), "1:02:05")
        self.assertEqual(mmss(-5), "0:00")


class StateFiles(TempStateDir):
    def test_missing_file_is_empty(self):
        self.assertEqual(statefiles.load("nothing.json"), {})

    def test_save_load_update(self):
        self.assertTrue(statefiles.save("a.json", {"x": 1}))
        statefiles.update("a.json", {"y": 2})
        self.assertEqual(statefiles.load("a.json"), {"x": 1, "y": 2})

    def test_broken_or_wrong_type_is_empty(self):
        with open(statefiles.path("bad.json"), "w") as f:
            f.write("{not json")
        with open(statefiles.path("list.json"), "w") as f:
            f.write("[1, 2]")
        self.assertEqual(statefiles.load("bad.json"), {})
        self.assertEqual(statefiles.load("list.json"), {})

    def test_failed_save_keeps_old_file_and_no_temp(self):
        statefiles.save("a.json", {"x": 1})
        with self.assertLogs(statefiles.logger, "WARNING"):
            self.assertFalse(statefiles.save("a.json", {"x": object()}))
        self.assertEqual(statefiles.load("a.json"), {"x": 1})
        self.assertEqual(sorted(os.listdir(self.tmp.name)), ["a.json"])

    def test_is_recent(self):
        self.assertTrue(statefiles.is_recent(time.time() - 60))
        self.assertFalse(statefiles.is_recent(time.time() - statefiles.RESTORE_WITHIN_S - 60))
        self.assertFalse(statefiles.is_recent(time.time() + 600))  # clock moved back
        self.assertFalse(statefiles.is_recent(None))
        self.assertFalse(statefiles.is_recent("garbage"))


class SaveDir(TempStateDir):
    def test_remember(self):
        savedir.remember(self.tmp.name)
        self.assertEqual(savedir.last_dir(), os.path.abspath(self.tmp.name))

    def test_forgotten_folder(self):
        statefiles.save(savedir.STATE_FILE, {"folder": os.path.join(self.tmp.name, "gone")})
        self.assertIsNone(savedir.last_dir())

    def test_first_reachable(self):
        new_sub = os.path.join(self.tmp.name, "not_made_yet")  # its drive is there
        missing = os.path.join(self.tmp.name, "no", "such", "place")
        self.assertEqual(savedir.first_reachable([missing, new_sub], "fb"), (new_sub, True))
        self.assertEqual(savedir.first_reachable([missing], "fb"), ("fb", False))
        self.assertEqual(savedir.first_reachable(None, "fb"), ("fb", False))


class Counters(unittest.TestCase):
    SNSPD = {"detector": "SNSPD", "counter": {
        "import_path": "qt3utils.hardware.singlequantum.websq_timed_counter",
        "class_name": "WebSqTimedCounter", "configure": {"host": "3.3.44.57", "counts_port": 12345}}}
    SPCM = {"daq_name": "Dev1", "signal_terminal": "PFI0", "signal_counter": "ctr2"}

    def test_kinds(self):
        self.assertFalse(counters.is_daq_counter(self.SNSPD))
        self.assertTrue(counters.is_daq_counter(self.SPCM))
        self.assertTrue(counters.is_daq_counter(None))

    def test_names(self):
        self.assertEqual(counters.detector_name(self.SNSPD), "SNSPD")
        self.assertEqual(counters.detector_name(self.SPCM), "SPCM")
        self.assertEqual(counters.source_text(self.SNSPD), "3.3.44.57:12345")
        self.assertEqual(counters.source_text(self.SPCM), "Dev1/PFI0 (ctr2)")


class FakeTk:
    def after(self, ms, fn):
        pass


class HubEvents(unittest.TestCase):
    def setUp(self):
        from qt3utils.applications.qt3microscope.hub import Hub
        self.hub = Hub(FakeTk())

    def pump(self, seconds):
        """Deliver worker results as the Tk loop would, for a while."""
        import time
        end = time.time() + seconds
        while time.time() < end:
            self.hub._poll()
            time.sleep(0.02)

    def test_listeners_run_in_turn_then_go(self):
        log = []
        self.hub.on_counting(lambda what, go: (log.append(("mirrors", what)), go()))
        self.hub.on_counting(lambda what, go: (log.append(("temp", what)), go()))
        self.hub.before_counting("The scope", lambda: log.append("go"))
        self.assertEqual(log, [("mirrors", "The scope"), ("temp", "The scope"), "go"])

    def test_waits_until_listener_is_ready(self):
        log, pending = [], []
        self.hub.on_counting(lambda what, go: pending.append(go))  # e.g. mirrors still moving
        self.hub.before_counting("scan", lambda: log.append("go"))
        self.assertEqual(log, [])
        pending[0]()
        self.assertEqual(log, ["go"])

    def test_broken_or_double_go_listener_never_blocks(self):
        log = []

        def broken(what, go):
            raise RuntimeError("boom")
        self.hub.on_counting(broken)
        self.hub.on_counting(lambda what, go: (go(), go()))
        with self.assertLogs("qt3utils.applications.qt3microscope.hub", "ERROR"):
            self.hub.before_counting("scan", lambda: log.append("go"))
        self.assertEqual(log, ["go"])

    def test_claims(self):
        from qt3utils.applications.qt3microscope.hub import ANALOG_IN, COUNTER, PIEZOS
        self.assertEqual(self.hub.blocked(), "")
        scan = self.hub.claim("An image scan is running.", COUNTER, PIEZOS)
        self.assertIsNotNone(scan)
        self.assertEqual(self.hub.blocked(), "An image scan is running.")
        self.assertIsNone(self.hub.claim("Optimizing Z.", PIEZOS))  # held: refused
        sweep = self.hub.claim("A Santec sweep is running.", ANALOG_IN)  # other part: fine
        self.assertEqual(self.hub.holder(ANALOG_IN), "A Santec sweep is running.")
        scan.release()
        scan.release()  # a second release does nothing
        self.assertEqual(self.hub.blocked(), "")
        self.assertEqual(self.hub.holder(ANALOG_IN), "A Santec sweep is running.")
        sweep.release()
        self.assertEqual(self.hub.holder(ANALOG_IN, COUNTER, PIEZOS), "")

    def test_after_daq_jobs_waits_for_queued_jobs(self):
        import threading
        gate, log = threading.Event(), []
        self.hub.worker("daq").submit("slow read", lambda: (gate.wait(5), log.append("read")))
        self.hub.after_daq_jobs(lambda: log.append("sweep"))
        self.pump(0.2)
        self.assertEqual(log, [])
        gate.set()
        self.pump(0.5)
        self.assertEqual(log, ["read", "sweep"])

if __name__ == "__main__":
    unittest.main()
