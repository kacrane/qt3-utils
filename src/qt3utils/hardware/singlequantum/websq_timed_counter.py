"""
WebSQ timed counter for qt3scan / qt3scope / QT3 Microscope.

Reads photon counts from the Single Quantum Atlas driver's counts stream
(port 12345) and sets the measurement period with JSON on port 12000. It has
the same method names as NidaqTimedRateCounter, plus a few the scans and the
scope use when they are there.

How the stream works: the driver sends one line, `unix_timestamp,ch1,ch2,...`,
at the end of every measurement period, nonstop, whether anyone reads it or
not. So (as in Single Quantum's own clients) a background thread
(CountsReader) takes in every line as it arrives and keeps it with its
arrival time. Then:

- sample_fresh_counts() (scans): counts from lines that STARTED after the
  call, i.e. after the stage has moved. Long pixels are split into k shorter
  lines (at most max_line_period each) so the wait for the next line to begin
  costs at most one short line, not one whole pixel.
- read_new_counts() (scope): every new sample since the last call, with its
  arrival time, so no line is dropped or read late.
- sample_batch_counts(): the next unread sample, in order (older callers).

The measurement period is only sent to the driver when it changes. Lines that
may hold counts from the old period are skipped.
"""

from __future__ import annotations

import logging
import math
import time
from typing import List, Optional, Tuple

import numpy as np

from qt3utils.hardware.singlequantum.websq_client import (
    CountsReader,
    websq_request,
)

logger = logging.getLogger(__name__)

# Last period (ms) this program sent to each driver, so a second counter
# (the scope, then a scan) doesn't resend the same value.
_device_period_ms: dict = {}


class WebSqTimedCounter:
    """
    Timed acquisition from WebSQ over Ethernet.

    Attributes
    ----------
    host : str
        Atlas driver IP on the lab LAN.
    counts_port : int
        TCP port for the counts stream (default 12345).
    control_port : int
        TCP port for JSON control (default 12000).
    detector_index : int
        0-based detector channel to read from each line.
    sample_time_in_seconds : float
        Integration time of one sample (one pixel, one scope point).
    read_timeout : float
        Seconds without any line before a read gives up (default 3).
    max_line_period : float
        Longest measurement period to ask the driver for, in seconds. A
        longer sample is the sum of several lines. Each extra line costs the
        driver's ~28 ms gap between lines, so keep this long (0.25 s).
    min_line_period : float
        Shortest period the driver really counts for (10 ms). A shorter
        sample still counts 10 ms and is scaled to the sample time.
    """

    def __init__(
        self,
        host: str = "192.168.1.1",
        counts_port: int = 12345,
        control_port: int = 12000,
        detector_index: int = 0,
        connect_timeout: float = 10.0,
        read_timeout: float = 3.0,
        auto_sync_period: bool = True,
        auto_enable_detectors: bool = False,
        max_line_period: float = 0.25,
        min_line_period: float = 0.01,
        start_guard: float = 0.002,
    ) -> None:
        self.host = host
        self.counts_port = counts_port
        self.control_port = control_port
        self.detector_index = detector_index
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.auto_sync_period = auto_sync_period
        self.auto_enable_detectors = auto_enable_detectors
        self.max_line_period = max_line_period
        self.min_line_period = min_line_period
        self.start_guard = start_guard

        self.sample_time_in_seconds = 1.0
        self.running = False
        self.read_lock = False  # kept for older callers
        self._reader: Optional[CountsReader] = None
        self._cursor = -1  # seq of the last line handed out by the stream methods
        self._fresh_after = 0.0  # perf_counter time: lines starting before it may hold the old period
        self.lines_per_sample = 1
        self.line_period_ms = 1000
        self.last_sample_info: dict = {}

    # -- settings -------------------------------------------------------------
    def configure(self, config_dict: dict) -> None:
        c = config_dict
        self.host = c.get("host", self.host)
        self.counts_port = int(c.get("counts_port", self.counts_port))
        self.control_port = int(c.get("control_port", self.control_port))
        self.detector_index = int(c.get("detector_index", self.detector_index))
        self.connect_timeout = float(c.get("connect_timeout", self.connect_timeout))
        self.read_timeout = float(c.get("read_timeout", self.read_timeout))
        self.auto_sync_period = bool(c.get("auto_sync_period", self.auto_sync_period))
        self.auto_enable_detectors = bool(c.get("auto_enable_detectors", self.auto_enable_detectors))
        self.max_line_period = float(c.get("max_line_period", self.max_line_period))
        self.min_line_period = float(c.get("min_line_period", self.min_line_period))
        self.start_guard = float(c.get("start_guard", self.start_guard))
        if "sample_time_in_seconds" in c:
            self.configure_sample_time(float(c["sample_time_in_seconds"]))

    def _plan(self, sample_time: float) -> Tuple[int, int]:
        """(lines per sample, line period in ms) for a sample time."""
        # TQLM measured 2026-12-14: the driver counts for the period, then
        # spends ~28 ms not counting before the next line, and never counts
        # less than 10 ms. So split only long samples, and never below 10 ms.
        k = max(1, math.ceil(sample_time / self.max_line_period - 1e-9))
        period_ms = max(int(round(self.min_line_period * 1000)), 1,
                        int(round(sample_time * 1000.0 / k)))
        return k, period_ms

    @property
    def line_period(self) -> float:
        return self.line_period_ms / 1000.0

    def configure_sample_time(self, sample_time: float) -> None:
        self.sample_time_in_seconds = float(sample_time)
        self.lines_per_sample, self.line_period_ms = self._plan(self.sample_time_in_seconds)
        if self.running and self.auto_sync_period:
            self._sync_measurement_period()

    def _send(self, payload: dict, what: str):
        try:
            return websq_request(self.host, self.control_port, payload, timeout=self.connect_timeout)
        except OSError as exc:
            raise ConnectionError(f"failed {what} on {self.host}:{self.control_port}: {exc}") from exc

    def _sync_measurement_period(self, force: bool = False) -> None:
        key = (self.host, self.control_port)
        old_ms = _device_period_ms.get(key)
        if not force and old_ms == self.line_period_ms:
            return
        replies = self._send({"command": "SetMeasurementPeriod", "value": self.line_period_ms,
                              "label": "InptMeasurementPeriod"}, "SetMeasurementPeriod")
        logger.debug("SetMeasurementPeriod %s ms -> %s", self.line_period_ms, replies)
        _device_period_ms[key] = self.line_period_ms
        # The line being counted when the command arrived can hold part of the
        # old period; only use lines that start after it has surely ended.
        old_s = (old_ms if old_ms else 1000) / 1000.0
        self._fresh_after = time.perf_counter() + old_s

    def _enable_detectors(self) -> None:
        replies = self._send({"command": "DetectorEnable", "label": "DetectorEnable", "value": True},
                             "DetectorEnable")
        logger.info("DetectorEnable on %s -> %s", self.host, replies)

    # -- start / stop -----------------------------------------------------------
    def start(self) -> None:
        if self.running:
            self.stop()
        self._reader = CountsReader(self.host, port=self.counts_port,
                                    connect_timeout=self.connect_timeout,
                                    stall_timeout=self.read_timeout)
        try:
            self._reader.start()
        except OSError as exc:
            self._reader = None
            raise ConnectionError(
                f"cannot connect counts stream to {self.host}:{self.counts_port}: {exc}") from exc
        self.running = True
        try:
            if self.auto_enable_detectors:
                self._enable_detectors()
            if self.auto_sync_period:
                # Always once per start: the WebSQ page or another program may have changed it.
                self._sync_measurement_period(force=True)
        except Exception:
            self.stop()
            raise
        self._cursor = -1

    def stop(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        self.running = False

    # -- reading ----------------------------------------------------------------
    def _timeout(self, n_lines: int) -> float:
        return max(2.0, 3.0 * n_lines * self.line_period + 1.0 + max(0.0, self._fresh_after - time.perf_counter()))

    def _value(self, line) -> float:
        counts = line.counts
        if not 0 <= self.detector_index < len(counts):
            raise IndexError(f"detector_index {self.detector_index} out of range "
                             f"(channel count {len(counts)})")
        return counts[self.detector_index]

    def _scale(self) -> float:
        # Lines are whole ms long; scale to exactly sample_time.
        return self.sample_time_in_seconds / (self.lines_per_sample * self.line_period)

    def sample_fresh_counts(self) -> float:
        """
        Counts in one sample that starts after this call (the stage has just
        moved). Waits for the next lines_per_sample lines that began after now.
        """
        if not self.running or self._reader is None:
            return 0.0
        t_call = time.perf_counter()
        start_after = max(t_call, self._fresh_after) + self.start_guard
        k, period = self.lines_per_sample, self.line_period

        def pick(lines):
            # A line's period started at its end time minus the period. The end time comes
            # from the driver's timestamp, so a line that arrived late is not taken for a fresh one.
            chosen = []
            for ln in reversed(lines):
                if ln.end - period < start_after:
                    break
                chosen.append(ln)
            if len(chosen) < k:
                return None
            chosen.reverse()
            return chosen[:k]

        last_before = self._reader.last_seq()
        chosen = self._reader.wait_for(pick, self._timeout(k + 1))
        # Lines that arrived after the call but started too early (during the move).
        skipped = max(0, chosen[0].seq - last_before - 1)
        self._cursor = max(self._cursor, chosen[-1].seq)
        total = sum(self._value(ln) for ln in chosen) * self._scale()
        self.last_sample_info = {"wait_s": chosen[-1].arrival - t_call, "lines": k, "skipped": skipped,
                                 "line_period_ms": self.line_period_ms}
        return float(total)

    def _ready_groups(self, lines) -> List[Tuple[float, float]]:
        """Group unread lines into samples of lines_per_sample: [(wall time, counts)]."""
        period = self.line_period
        max_lag = max(1.0, 5 * self.sample_time_in_seconds)
        newest = lines[-1].arrival if lines else 0.0
        usable = []
        for ln in reversed(lines):  # newest first; stop at the first line already handed out
            if ln.seq <= self._cursor or newest - ln.arrival > max_lag:  # never hand out stale backlog
                break
            if ln.end - period >= self._fresh_after:
                usable.append(ln)
        usable.reverse()
        k = self.lines_per_sample
        groups = []
        for i in range(0, len(usable) - k + 1, k):
            g = usable[i:i + k]
            groups.append((g[-1].wall, sum(self._value(ln) for ln in g) * self._scale(), g[-1].seq))
        return groups

    def read_new_counts(self) -> List[Tuple[float, float]]:
        """
        Every complete sample since the last call, oldest first, as
        (time.time() of arrival, counts). Waits for at least one.
        """
        if not self.running or self._reader is None:
            return []
        groups = self._reader.wait_for(lambda lines: self._ready_groups(lines) or None,
                                       self._timeout(self.lines_per_sample + 1))
        self._cursor = groups[-1][2]
        return [(w, c) for w, c, _ in groups]

    def sample_batch_counts(self) -> float:
        """The next unread sample, in order (waits for it if needed)."""
        if not self.running or self._reader is None:
            return 0.0
        groups = self._reader.wait_for(lambda lines: self._ready_groups(lines) or None,
                                       self._timeout(self.lines_per_sample + 1))
        wall, counts, seq = groups[0]
        self._cursor = seq
        return float(counts)

    def sample_nbatches_counts(self, n_batches: int = 1, sum_counts: bool = True) -> np.ndarray:
        arr = np.asarray([self.sample_batch_counts() for _ in range(n_batches)], dtype=np.float64)
        if sum_counts:
            return np.array([float(np.sum(arr))], dtype=np.float64)
        return arr

    def drain_buffered_counts(self) -> int:
        """Skip every line received so far. Returns how many were skipped."""
        if not self.running or self._reader is None:
            return 0
        last = self._reader.last_seq()
        skipped = max(0, last - self._cursor)
        self._cursor = max(self._cursor, last)
        if skipped:
            logger.info("Drained %d buffered SNSPD lines", skipped)
        return skipped
