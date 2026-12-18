"""
Instrument hub for QT3 Microscope.

Each device gets one worker thread and one queue, so two panels never talk
to the same instrument at the same time, and a slow device never freezes
the window. Panels hand the hub a function to run; the result comes back
on the Tk thread through ``on_done(ok, result)``.
"""

import logging
import queue
import threading
import time

logger = logging.getLogger(__name__)
# Panel messages (Hub.post) go to the Log at INFO even when other modules
# only log warnings.
status_logger = logging.getLogger("qt3utils.applications.qt3microscope.status")
status_logger.setLevel(logging.INFO)

# With verbose logging on (File > Preferences), every job is logged at DEBUG
# with how long it took, except these frequent ones, which are logged only
# when they take longer than SLOW_S.
REPEATING = {"scope read", "power read", "ping"}
SLOW_S = 1.0


# The parts of the setup a long job can claim (Hub.claim). Every short DAQ job
# (a power reading, a piezo move, a flip mirror) runs on the one "daq" worker,
# so those never overlap; a claim is for jobs that hold a part for a while
# (scans, Santec sweeps) so the others wait or say who has it.
ANALOG_IN = "analog in"   # the DAQ analog inputs (photodiodes)
COUNTER = "counter"       # the photon counter (DAQ SPCM counter or SNSPD)
PIEZOS = "piezos"         # the scan piezos


class Claim:
    """Held parts; release() once (more calls do nothing)."""

    def __init__(self, hub, reason, parts):
        self._hub = hub
        self.reason = reason
        self.parts = tuple(parts)

    def release(self):
        if self in self._hub._claims:
            self._hub._claims.remove(self)


def _short(value, limit=80):
    """A short text of a job's result for the verbose log."""
    try:
        text = repr(value)
    except Exception:
        text = type(value).__name__
    return text if len(text) <= limit else text[:limit] + "..."


class DeviceWorker:
    """Runs jobs for one device, one at a time, on its own thread."""

    def __init__(self, name, results):
        self.name = name
        self._jobs = queue.Queue()
        self._results = results
        self._thread = threading.Thread(target=self._loop, name=f"hub-{name}", daemon=True)
        self._thread.start()

    def submit(self, job, fn, on_done=None, quiet=False):
        self._jobs.put((job, fn, on_done, quiet))

    def pending(self):
        return self._jobs.qsize()

    def wait_idle(self, timeout):
        """Wait (up to timeout seconds) until every submitted job has finished."""
        end = time.time() + timeout
        while self._jobs.unfinished_tasks and time.time() < end:
            time.sleep(0.02)

    def _loop(self):
        while True:
            job, fn, on_done, quiet = self._jobs.get()
            t0 = time.perf_counter()
            try:
                result = fn()
                if logger.isEnabledFor(logging.DEBUG):
                    dt = time.perf_counter() - t0
                    if job not in REPEATING or dt > SLOW_S:
                        logger.debug("%s: %s took %.3f s -> %s", self.name, job, dt, _short(result))
                self._results.put((on_done, True, result))
            except Exception as e:  # report every failure back to the panel
                logger.warning("%s: %s failed: %r", self.name, job, e, exc_info=not quiet)
                self._results.put((on_done, False, e))
            finally:
                self._jobs.task_done()


class Hub:
    """Owns the device workers and delivers their results to the Tk thread."""

    def __init__(self, tk_widget, poll_ms=50):
        self._tk = tk_widget
        self._poll_ms = poll_ms
        self._results = queue.Queue()
        self._workers = {}
        self._closers = []
        self._closed = False
        self._listeners = []
        self._counting = []   # fn(what, go) run before photon counting starts
        self._claims = []     # Claim: who holds the analog inputs, counter, piezos
        self._tk.after(self._poll_ms, self._poll)

    # ----- shared events between panels --------------------------------------
    def on_counting(self, fn):
        """Sign fn(what, go) up to run just before photon counting starts (the
        scope, a scan, a Santec sweep). what names who is counting ("The
        scope", "An image scan", ...). fn must call go() once when it is ready,
        e.g. after the flip mirrors have moved; the next one then runs. The
        order panels sign up in does not matter."""
        self._counting.append(fn)

    def before_counting(self, what, go):
        """Run every on_counting function in turn, then go()."""
        listeners = list(self._counting)

        def step(i):
            if i >= len(listeners):
                go()
                return
            done = [False]

            def next_once():
                if not done[0]:
                    done[0] = True
                    step(i + 1)
            try:
                listeners[i](what, next_once)
            except Exception:
                logger.exception("before-counting step failed")
                next_once()  # a broken listener never stops a measurement

        step(0)

    # ----- who holds the shared DAQ parts ------------------------------------
    def claim(self, reason, *parts):
        """Take parts of the setup (ANALOG_IN, COUNTER, PIEZOS) for a long job.
        reason is what the others show, e.g. "An image scan is running.".
        Returns a Claim to release() when done, or None if any part is held."""
        if self.holder(*parts):
            return None
        c = Claim(self, reason, parts)
        self._claims.append(c)
        return c

    def holder(self, *parts):
        """The reason of the claim holding any of these parts, or ""."""
        for c in self._claims:
            if any(p in c.parts for p in parts):
                return c.reason
        return ""

    def blocked(self):
        """Why the counter and piezos are taken (e.g. "An image scan is
        running."), or "" when they are free."""
        return self.holder(COUNTER, PIEZOS)

    def after_daq_jobs(self, fn):
        """Run fn() on the Tk thread once every DAQ job queued so far is done
        (e.g. a power reading already under way when a sweep claims the inputs)."""
        self.worker("daq").submit("wait for DAQ", lambda: None, lambda ok, r: fn(), quiet=True)

    # ----- status messages (the panels' old message lines) -------------------
    def on_message(self, fn):
        """fn(source, text, level) runs on every post() (the window's status bar)."""
        self._listeners.append(fn)

    def post(self, source, text, level="info"):
        """A panel's message: to the Log, and to the status bar at the bottom."""
        status_logger.log(logging.WARNING if level in ("warning", "error") else logging.INFO,
                          "%s: %s", source, text)
        for fn in self._listeners:
            try:
                fn(source, text, level)
            except Exception:
                logger.exception("status listener failed")

    def worker(self, name):
        if name not in self._workers:
            self._workers[name] = DeviceWorker(name, self._results)
        return self._workers[name]

    def on_close(self, fn):
        """Register a function to run when the window closes."""
        self._closers.append(fn)

    def close(self):
        self._closed = True
        for fn in self._closers:
            try:
                fn()
            except Exception as e:
                logger.warning("close step failed: %r", e)
        # Let close-time jobs (e.g. stopping the DAQ counter) finish before exit.
        for w in self._workers.values():
            w.wait_idle(3.0)

    def _poll(self):
        try:
            while True:
                on_done, ok, result = self._results.get_nowait()
                if on_done is not None:
                    try:
                        on_done(ok, result)
                    except Exception:
                        logger.exception("panel callback failed")
        except queue.Empty:
            pass
        if not self._closed:
            self._tk.after(self._poll_ms, self._poll)
