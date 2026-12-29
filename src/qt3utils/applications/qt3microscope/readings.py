"""Live readings that panels share with Tools > Power meter.

A panel that measures something (the power panel's photodiodes, the scope's
SPCM or SNSPD counts) declares a source once and publishes each new reading.
The meter window only reads from here, so it never opens hardware itself and
never competes with a panel for the DAQ or the counter.
"""
import collections
import time

HISTORY_S = 10.0  # readings older than this are dropped


class Source:
    def __init__(self, key, label, unit, start=None, running=None, order=0):
        self.key = key
        self.label = label
        self.unit = unit
        self.start = start        # fn() that starts the panel's readings, or None
        self.running = running    # fn() -> bool: is the panel taking readings now
        self.order = order
        self.history = collections.deque()  # (wall time, value)
        self.note = ""            # e.g. "WL in": readings are paused for a reason
        self.updated = 0.0

    def add(self, values, times=None, now=None):
        now = time.time() if now is None else now
        if times is None:
            times = [now] * len(values)
        for t, v in zip(times, values):
            self.history.append((t, float(v)))
        self.updated = now
        cut = now - HISTORY_S
        while self.history and self.history[0][0] < cut:
            self.history.popleft()

    def average(self, window_s, now=None):
        """Mean of the readings from the last window_s seconds (the newest
        reading alone if window_s is 0 or nothing is that recent)."""
        if not self.history:
            return None
        if window_s <= 0:
            return self.history[-1][1]
        newest = self.history[-1][0]
        cut = newest - window_s
        vals = [v for t, v in self.history if t >= cut]
        return sum(vals) / len(vals) if vals else self.history[-1][1]

    def age(self, now=None):
        if not self.updated:
            return None
        return (time.time() if now is None else now) - self.updated


class Readings:
    def __init__(self):
        self.sources = {}

    def declare(self, key, label, unit, start=None, running=None, order=None):
        src = self.sources.get(key)
        if src is None:
            src = Source(key, label, unit, start, running,
                         order=len(self.sources) if order is None else order)
            self.sources[key] = src
        else:
            src.label, src.unit = label, unit
            if start is not None:
                src.start = start
            if running is not None:
                src.running = running
        return src

    def publish(self, key, values, times=None, label=None, unit=None, note=""):
        """New readings for a declared source. A change of unit (e.g. the scope
        switching from counts to a photodiode) clears the old readings."""
        src = self.sources.get(key)
        if src is None:
            return
        if label is not None:
            src.label = label
        if unit is not None and unit != src.unit:
            src.unit = unit
            src.history.clear()
        src.note = note
        if values:
            src.add(values, times)
        elif note:
            src.updated = time.time()

    def ordered(self):
        return sorted(self.sources.values(), key=lambda s: s.order)

    def get(self, key):
        return self.sources.get(key)
