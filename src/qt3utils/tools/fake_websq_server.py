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
                    c.sendall(json.dumps(reply).encode() + ETB)

    def _handle(self, msg):
        if msg.get("command") == "SetMeasurementPeriod":
            self.period_ms = int(msg["value"])
            return {"label": "InptMeasurementPeriod", "value": self.period_ms}
        if msg.get("request") == "labelProps":
            return {"label": "InptMeasurementPeriod", "value": self.period_ms}
        return {"label": msg.get("label", ""), "value": msg.get("value")}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--counts-port", type=int, default=12345)
    ap.add_argument("--control-port", type=int, default=12000)
    ap.add_argument("--rate", type=float, default=10000.0, help="mean counts/s on channel 1")
    args = ap.parse_args()
    srv = FakeWebSQ(args.host, args.counts_port, args.control_port, rate=args.rate).start()
    print(f"Fake WebSQ on {args.host}: counts {srv.counts_port}, control {srv.control_port}. Ctrl+C stops.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.close()


if __name__ == "__main__":
    main()
