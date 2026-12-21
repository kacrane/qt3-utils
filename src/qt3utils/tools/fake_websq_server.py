"""
A stand-in for the Single Quantum Atlas driver, for testing without the SNSPD.

It serves the counts stream (one line `unix_timestamp,ch1,ch2,...` per
measurement period, nonstop) and the JSON control port (SetMeasurementPeriod,
DetectorEnable, labelProps), the way the real driver does.

Counts are Poisson with a mean rate you can change while it runs, so a test
can check that a sample only holds counts from after a change.

Run it on its own:

    python3 -m qt3utils.tools.fake_websq_server --rate 50000

then point the counter at 127.0.0.1 (counts port 12345, control port 12000).
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import time

import numpy as np

ETB = b"\x17"


class FakeWebSQ:
    def __init__(self, host="127.0.0.1", counts_port=12345, control_port=12000,
                 period_ms=100, rate=10000.0, channels=2, poisson=True, latency_s=0.0, burst=1, gap_ms=0.0, min_period_ms=1):
        self.host = host
        self.counts_port = counts_port
        self.control_port = control_port
        self.period_ms = int(period_ms)
        self.temperature_k = 2.39  # TemperatureHistory answers this (change it to test the SNSPD T chip)
        self.channels = channels
        self.poisson = poisson
        self.latency_s = latency_s
        self.gap_ms = gap_ms  # dead time between lines (TQLM driver: ~28 ms)
        self.min_period_ms = min_period_ms  # TQLM driver never counts less than 10 ms
        self.burst = burst  # send lines in bunches of this many (as a busy network can)
        self._held = b""
        self._n_held = 0
        self._rate_changes = [(0.0, float(rate))]  # (perf_counter time, counts/s), in order
        self._lock = threading.Lock()
        self._stop = False
        self._clients = []
        self.commands = []  # every control command received, for tests
        self._rng = np.random.default_rng(1)
        # Bias, IV scan and latching, for the SNSPD section (2026-12-18).
        self.bias = [12.25, 27.8, 30.05, 29.3, 26.05, 26.05, 43.05, 41.05]
        self.critical_ua = [14.0, 31.0, 33.0, 32.0, 29.0, 29.0, 46.0, 44.0]
        self.latched = [False] * 8
        self.iv_settings = {"IVScanStart": 0.0, "IVScanEnd": 20.0, "IVScanIncrement": 0.5}
        self.iv_running = False
        self.auto_running = False
        self.dark_auto = [100.0] * 8
        self.bias_auto = [0.0] * 8
        self.iv_points, self.ic_points = [], []

    # rate as a function of time (piecewise constant), integrated exactly
    def set_rate(self, rate: float) -> float:
        """Change the mean rate now; returns the perf_counter time of the change."""
        t = time.perf_counter()
        with self._lock:
            self._rate_changes.append((t, float(rate)))
        return t

    def _expected(self, t0: float, t1: float) -> float:
        with self._lock:
            changes = list(self._rate_changes)
        total = 0.0
        for i, (ts, r) in enumerate(changes):
            te = changes[i + 1][0] if i + 1 < len(changes) else float("inf")
            a, b = max(t0, ts), min(t1, te)
            if b > a:
                total += r * (b - a)
        return total

    def start(self):
        self._csock = self._listen(self.counts_port)
        self._ksock = self._listen(self.control_port)
        self.counts_port = self._csock.getsockname()[1]
        self.control_port = self._ksock.getsockname()[1]
        for target in (self._accept_counts, self._accept_control, self._produce):
            threading.Thread(target=target, daemon=True).start()
        return self

    def close(self):
        self._stop = True
        for s in [self._csock, self._ksock] + self._clients:
            try:
                s.close()
            except OSError:
                pass

    def _listen(self, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, port))
        s.listen(8)
        return s

    def _accept_counts(self):
        while not self._stop:
            try:
                c, _ = self._csock.accept()
            except OSError:
                return
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._clients.append(c)

    def _produce(self):
        # Free running, like the driver: each period starts where the last ended.
        t_start = time.perf_counter()
        while not self._stop:
            period = max(self.period_ms, self.min_period_ms) / 1000.0
            t_end = t_start + period
            while True:
                now = time.perf_counter()
                if now >= t_end:
                    break
                time.sleep(min(0.0005, t_end - now))
            mean = self._expected(t_start, t_end)
            vals = []
            for ch in range(self.channels):
                m = mean if ch == 0 else mean * 0.01
                if ch < len(self.latched) and self.latched[ch]:
                    # latched: 0, but a short burst about once a second (TQLM 2026-12-21)
                    m = mean * 0.2 if (t_end % 1.1) < 0.1 else 0.0
                vals.append(int(self._rng.poisson(m)) if self.poisson else int(round(m)))
            line = (f"{time.time():.3f}," + ",".join(str(v) for v in vals) + "\n").encode()
            if self.latency_s:
                time.sleep(self.latency_s)
            self._held += line
            self._n_held += 1
            if self._n_held < self.burst:
                t_start = t_end
                continue
            line, self._held, self._n_held = self._held, b"", 0
            with self._lock:
                clients = list(self._clients)
            for c in clients:
                try:
                    c.sendall(line)
                except OSError:
                    with self._lock:
                        if c in self._clients:
                            self._clients.remove(c)
            # A new period takes effect at the next line, as on the driver.
            t_start = t_end + self.gap_ms / 1000.0
            while time.perf_counter() < t_start:
                time.sleep(0.0005)

    def _accept_control(self):
        while not self._stop:
            try:
                c, _ = self._ksock.accept()
            except OSError:
                return
            threading.Thread(target=self._control_client, args=(c,), daemon=True).start()

    def _control_client(self, c):
        buf = b""
        with c:
            while not self._stop:
                try:
                    chunk = c.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf or (buf.strip().endswith(b"}")):
                    if b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                    else:
                        raw, buf = buf, b""
                    if not raw.strip():
                        continue
                    msg = json.loads(raw)
                    self.commands.append(msg)
                    reply = self._handle(msg)
                    for r in (reply if isinstance(reply, list) else [reply]):
                        c.sendall(json.dumps(r).encode() + ETB)

    def _handle(self, msg):
        cmd, label, req = msg.get("command"), msg.get("label"), msg.get("request")
        if cmd == "SetBiasCurrent":
            self.bias = [float(b) for b in msg["value"]]
            for i, b in enumerate(self.bias):
                if b < 1.0:
                    self.latched[i] = False  # a latched SNSPD recovers when the bias goes to ~0
                elif b > self.critical_ua[i]:
                    self.latched[i] = True
            return {"label": "BiasCurrent", "value": self.bias}
        if cmd == "IVScanEnable":
            if msg.get("value") and not self.iv_running:
                threading.Thread(target=self._iv_scan, daemon=True).start()
            else:
                self.iv_running = False
            return {"label": "IVScanEnable", "value": bool(msg.get("value"))}
        if cmd == "AutoCaliBiasCurrents":
            if msg.get("value") and not self.auto_running:
                threading.Thread(target=self._auto, daemon=True).start()
            else:
                self.auto_running = False
            return {"label": "StartAutoIV", "value": bool(msg.get("value"))}
        if cmd is None and label in self.iv_settings:
            self.iv_settings[label] = float(msg["value"])
            return {"label": label, "value": self.iv_settings[label]}
        if cmd is None and label == "DarkCountsAutoIV":
            self.dark_auto = [float(v) for v in msg["value"]]
            return {"label": label, "value": self.dark_auto}
        if req in self.iv_settings:
            return {"label": req, "value": self.iv_settings[req]}
        if req == "InptMeasurementPeriod":
            return {"label": req, "value": self.period_ms}
        if req == "IVScanEnable":
            return {"label": req, "value": self.iv_running}
        if req == "StartAutoIV":
            return {"label": req, "value": self.auto_running}
        if req == "DarkCountsAutoIV":
            return {"label": req, "value": self.dark_auto}
        if req == "BiasCurrentAutoIV":
            return {"label": req, "value": self.bias_auto}
        if req == "BiasCurrent":
            return {"label": req, "value": self.bias}
        if req == "IVHistory":
            return [{"label": "iv_scan_history", "value": {"value": list(self.iv_points)}},
                    {"label": "ic_scan_history", "value": {"value": list(self.ic_points)}}]
        if msg.get("command") == "SetMeasurementPeriod":
            self.period_ms = int(msg["value"])
            return {"label": "InptMeasurementPeriod", "value": self.period_ms}
        if msg.get("request") == "labelProps":
            return {"label": "InptMeasurementPeriod", "value": self.period_ms}
        # Read-only values as the TQLM driver (WebSQ 6.0.1) gave them on 2026-12-17/18.
        req = msg.get("request")
        fixed = {"NumberOfDetectors": 8, "SoftwareVersion": "6.0.1", "DetectorEnable": True,
                 "TriggerLevel": [100, 100, 100, 100, 200, 200, 200, 200]}
        if req in fixed:
            return {"label": req, "value": fixed[req]}
        if req == "TemperatureHistory":
            stamp = time.strftime("%d-%b-%y %H:%M:%S.000")
            return {"label": "temperature_long_memory",
                    "value": {"x": [stamp], "T": [self.temperature_k], "T2": [40.0]}}
        return {"label": msg.get("label", ""), "value": msg.get("value")}


    def _point(self, b):
        stamp = time.strftime("%d-%b-%y %H:%M:%S.000")
        iv, ic = {"biasCurrent": b, "x": stamp}, {"biasCurrent": b, "x": stamp}
        for i in range(8):
            ic_ua = self.critical_ua[i]
            iv[f"v{i + 1}"] = 0.002 * b if b < ic_ua else 0.8 + 0.01 * b  # jumps at the critical current
            # counts rise to a plateau (as TQLM's channel 1, 2026-12-18), 0 once switched
            rate = 6000.0 / (1.0 + float(np.exp(-(b - (ic_ua - 3.0)) / 0.8)))
            ic[f"y{i + 1}"] = 0.0 if b >= ic_ua else round(rate * self.period_ms / 1000.0, 1)
        return iv, ic

    def _iv_scan(self):
        self.iv_running = True
        self.iv_points, self.ic_points = [], []
        a, e, d = (self.iv_settings[k] for k in ("IVScanStart", "IVScanEnd", "IVScanIncrement"))
        b = a
        while self.iv_running and (b <= e + 1e-9 if d > 0 else b >= e - 1e-9):
            iv, ic = self._point(round(b, 4))
            self.iv_points.append(iv)
            self.ic_points.append(ic)
            time.sleep(max(self.period_ms, 10) / 1000.0 + 0.05)
            b += d
        self.bias = [0.0] * len(self.bias)  # the TQLM driver leaves every bias at 0 after its scan
        self.iv_running = False

    def _auto(self):
        self.auto_running = True
        for _ in range(20):
            if not self.auto_running:
                return
            time.sleep(0.1)
        self.bias_auto = [round(ic - 1.5 * float(np.log(50.0 / max(dc, 1e-3))) if dc < 50 else ic - 0.2, 2)
                          for ic, dc in zip(self.critical_ua, self.dark_auto)]
        self.auto_running = False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--counts-port", type=int, default=12345)
    ap.add_argument("--control-port", type=int, default=12000)
    ap.add_argument("--rate", type=float, default=10000.0, help="mean counts/s on channel 1")
    ap.add_argument("--temperature", type=float, default=2.39, help="K, for TemperatureHistory")
    ap.add_argument("--latch-after", type=float, default=0.0, help="s until channel 1 latches (0: never)")
    args = ap.parse_args()
    srv = FakeWebSQ(args.host, args.counts_port, args.control_port, rate=args.rate).start()
    srv.temperature_k = args.temperature
    if args.latch_after:
        def latch():
            time.sleep(args.latch_after)
            srv.latched[0] = True
            print("Channel 1 latched (bias to ~0 and back resets it).")
        threading.Thread(target=latch, daemon=True).start()
    print(f"Fake WebSQ on {args.host}: counts {srv.counts_port}, control {srv.control_port}. Ctrl+C stops.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.close()


if __name__ == "__main__":
    main()
