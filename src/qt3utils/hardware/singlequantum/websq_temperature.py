"""
Read the SNSPD cryostat temperature from the Single Quantum driver (WebSQ 6.0.1).

The driver's Temperature web page (http://<host>/temperature, 2026-12-17) asks
over its websocket for {"request": "TemperatureHistory"} and then
{"request": "Temperature"}; the driver answers with label "temperature"
({x, T, T2}) about once a second. Its download button fetches /downloadT, a
text file whose last line is the newest reading: "<date> <time> <T K> <V>".

read_temperature() tries, in order, and remembers which one worked:
  1. the control port (12000): {"request": "Temperature", "value": "None"},
     then {"request": "TemperatureHistory", "value": "None"}
  2. GET http://<host>/downloadT (only the end of the file is kept)
Only read requests are sent; nothing on the driver changes.

Test on TQLM:
    python -m qt3utils.hardware.singlequantum.websq_temperature --host 3.3.44.57
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import socket
import sys
import time
import urllib.request
from typing import Optional, Tuple

ETB = b"\x17"
logger = logging.getLogger(__name__)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # lab LAN: no proxy
_LINE = re.compile(r"^\s*\d{1,2}-[A-Za-z]{3}-\d{2}\s+\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\s+([-+0-9.eE]+)")


def _last_number(v) -> Optional[float]:
    """T may come as a number, a string or a list (history): take the newest."""
    if isinstance(v, (list, tuple)):
        return _last_number(v[-1]) if v else None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def temperature_from_message(msg) -> Optional[float]:
    """The T value of a driver message labelled temperature / temperature_long_memory."""
    if not isinstance(msg, dict):
        return None
    label = str(msg.get("label", "")).lower()
    if label not in ("temperature", "temperature_long_memory"):
        return None
    val = msg.get("value")
    if isinstance(val, dict):
        return _last_number(val.get("T"))
    return _last_number(val)


def _control_port(host, port, request, timeout) -> Optional[float]:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps({"request": request, "value": "None"}) + "\n").encode())
        data, end = b"", time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            *done, data = data.split(ETB)
            for part in done:
                try:
                    t = temperature_from_message(json.loads(part.decode("utf-8", errors="replace")))
                except ValueError:
                    continue
                if t is not None:
                    return t
    return None


def temperature_from_download(text: str) -> Optional[float]:
    """Newest T in /downloadT's text (data lines: '16-Dec-26 08:17:17.899  2.4  1.6331')."""
    for line in reversed(text.splitlines()):
        m = _LINE.match(line)
        if m:
            return float(m.group(1))
    return None


def _download(host, timeout, keep=8192) -> Optional[float]:
    with OPENER.open(f"http://{host}/downloadT", timeout=timeout) as r:
        tail = b""
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            tail = (tail + chunk)[-keep:]
    return temperature_from_download(tail.decode("utf-8", errors="replace"))


METHODS = ("control:Temperature", "control:TemperatureHistory", "web:downloadT")
_works = {}  # host -> method that last worked


def read_temperature(host: str, control_port: int = 12000, timeout: float = 3.0,
                     verbose: bool = False) -> Tuple[Optional[float], str]:
    """(T in K or None, method or the reason it failed)."""
    order = list(METHODS)
    if host in _works:
        order.remove(_works[host])
        order.insert(0, _works[host])
    errors = []
    for method in order:
        t, why = _try(method, host, control_port, timeout)
        if verbose:
            print(f"  {method}: {t if t is not None else why}")
        if t is not None:
            _works[host] = method
            return t, method
        errors.append(f"{method}: {why}")
    _works.pop(host, None)
    return None, "; ".join(errors)


def _try(method, host, control_port, timeout):
    try:
        if method.startswith("control:"):
            t = _control_port(host, control_port, method.split(":", 1)[1], timeout)
        else:
            t = _download(host, max(timeout, 5.0))
    except Exception as exc:  # noqa: BLE001 - report every method's problem
        return None, repr(exc)
    return t, ("no temperature in the reply" if t is None else method)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="3.3.44.57")
    ap.add_argument("--control-port", type=int, default=12000)
    ap.add_argument("--timeout", type=float, default=3.0)
    args = ap.parse_args(argv)
    print(f"SNSPD temperature from {args.host} (read-only)")
    found = False
    for method in METHODS:
        t, why = _try(method, args.host, args.control_port, args.timeout)
        found = found or t is not None
        print(f"  {method:28s} {f'{t:.2f} K' if t is not None else why}")
    print("At least one way works." if found else "No way worked: copy this into the thread.")
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
