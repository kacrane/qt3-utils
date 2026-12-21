"""
Bias current, IV scan ("Critical Current Check") and automatic bias finder
of the Single Quantum driver (WebSQ 6.0.1), over the control port (12000).

The messages are the ones the driver's own web pages send (index and
/ivcurve page source, 2026-12-18):

  read a value          {"request": "<label>"}  -> {"label": ..., "value": ...}
  set the bias          {"command": "SetBiasCurrent", "label": "BiasCurrent",
                         "value": [all channels, µA], "index": <channel - 1>}
  IV scan settings      {"label": "IVScanStart" | "IVScanEnd" | "IVScanIncrement", "value": µA}
  start / stop IV scan  {"command": "IVScanEnable", "label": "IVScanEnable", "value": true/false}
  IV scan results       {"request": "IVHistory"} -> "iv_scan_history" (monitor V per channel)
                        and "ic_scan_history" (counts per channel), each
                        {"value": [{"biasCurrent", "x", "v1".."v8" | "y1".."y8"}, ...]}
  bias finder           {"label": "DarkCountsAutoIV", "value": [Hz per channel]},
                        {"command": "AutoCaliBiasCurrents", "label": "StartAutoIV", "value": true/false},
                        result {"request": "BiasCurrentAutoIV"} (0 = not found)
  measurement period    {"command": "SetMeasurementPeriod", "label": "InptMeasurementPeriod", "value": ms}

The driver runs its IV scan on every channel at once, as on its web page.
"""

from __future__ import annotations

import json
import logging
import socket
import time
from typing import Any, Dict, List, Optional

ETB = b"\x17"
logger = logging.getLogger(__name__)


def exchange(host: str, port: int, payload: Dict[str, Any], timeout: float = 3.0,
             want: Optional[set] = None, quiet_s: float = 0.4) -> List[Dict[str, Any]]:
    """Send one message; return every JSON reply that arrives. Stops when all
    labels in want arrived, or quiet_s after the last reply, or at timeout."""
    msgs: List[Dict[str, Any]] = []
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall((json.dumps(payload) + "\n").encode())
        data, end, last = b"", time.monotonic() + timeout, None
        while time.monotonic() < end:
            wait = end - time.monotonic()
            if last is not None and want is None:
                wait = min(wait, max(0.01, last + quiet_s - time.monotonic()))
            sock.settimeout(max(0.01, wait))
            try:
                chunk = sock.recv(1 << 20)
            except socket.timeout:
                if last is not None:
                    break
                continue
            if not chunk:
                break
            data += chunk
            *done, data = data.split(ETB)
            for part in done:
                part = part.strip()
                if not part:
                    continue
                try:
                    msgs.append(json.loads(part.decode("utf-8", errors="replace")))
                except ValueError:
                    logger.debug("not JSON from the driver: %r", part[:200])
                last = time.monotonic()
            if want is not None and want <= {m.get("label") for m in msgs if isinstance(m, dict)}:
                break
    return msgs


def request(host, port, label, timeout=3.0):
    """The value the driver gives for a label, or None if it does not answer."""
    for m in exchange(host, port, {"request": label}, timeout=timeout, want={label}):
        if isinstance(m, dict) and m.get("label") == label:
            return m.get("value")
    return None


def send(host, port, payload, timeout=2.0):
    """Send a setting; return whatever the driver answers (often nothing)."""
    try:
        return exchange(host, port, payload, timeout=timeout, quiet_s=0.3)
    except socket.timeout:
        return []


def set_bias(host, port, channel, microamps, timeout=3.0):
    """Set one channel's bias (channel counted from 1); keeps the others.
    Returns the bias list read back after the change."""
    bias = request(host, port, "BiasCurrent", timeout)
    if not isinstance(bias, list) or not 0 < channel <= len(bias):
        raise RuntimeError(f"the driver did not give the bias currents ({bias!r})")
    new = [float(b) for b in bias]
    new[channel - 1] = round(float(microamps), 3)
    send(host, port, {"command": "SetBiasCurrent", "label": "BiasCurrent", "value": new,
                      "index": channel - 1}, timeout)
    time.sleep(0.2)
    back = request(host, port, "BiasCurrent", timeout)
    if isinstance(back, list) and len(back) >= channel and abs(float(back[channel - 1]) - new[channel - 1]) > 0.005:
        # Older drivers: one command for all channels.
        send(host, port, {"command": "SetAllBias", "value": new}, timeout)
        time.sleep(0.2)
        back = request(host, port, "BiasCurrent", timeout)
    return back


def restore_bias(host, port, wanted, timeout=3.0):
    """Put every channel back to the wanted list (after an IV scan, which
    leaves the driver's bias at 0: TQLM 2026-12-18). One SetBiasCurrent per
    channel that differs. Returns the bias list read back."""
    now = request(host, port, "BiasCurrent", timeout)
    if not isinstance(now, list):
        raise RuntimeError(f"the driver did not give the bias currents ({now!r})")
    cur = [float(b) for b in now]
    for i, want in enumerate(wanted[:len(cur)]):
        if abs(cur[i] - float(want)) > 0.005:
            cur[i] = round(float(want), 3)
            send(host, port, {"command": "SetBiasCurrent", "label": "BiasCurrent", "value": list(cur),
                              "index": i}, timeout)
            time.sleep(0.1)
    time.sleep(0.2)
    return request(host, port, "BiasCurrent", timeout)


def set_value(host, port, label, value, timeout=2.0):
    """An IV page setting (IVScanStart, IVScanEnd, IVScanIncrement, DarkCountsAutoIV)."""
    return send(host, port, {"label": label, "value": value}, timeout)


def set_period(host, port, ms, timeout=2.0):
    return send(host, port, {"command": "SetMeasurementPeriod", "label": "InptMeasurementPeriod",
                             "value": int(ms)}, timeout)


def iv_scan(host, port, on, timeout=2.0):
    return send(host, port, {"command": "IVScanEnable", "label": "IVScanEnable", "value": bool(on)}, timeout)


def auto_bias(host, port, on, timeout=2.0):
    return send(host, port, {"command": "AutoCaliBiasCurrents", "label": "StartAutoIV", "value": bool(on)},
                timeout)


def _points(value, key, channel):
    """[(bias µA, value)] for one channel from a history/graph message value."""
    if isinstance(value, dict):
        value = value.get("value", [])
    out = []
    for d in value or []:
        if not isinstance(d, dict):
            continue
        try:
            out.append((float(d["biasCurrent"]), float(d[f"{key}{channel}"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def iv_history(host, port, channel, timeout=5.0):
    """(IV points [(µA, V)], counts points [(µA, counts)]) of the last IV scan, one channel."""
    msgs = exchange(host, port, {"request": "IVHistory"}, timeout=timeout,
                    want={"iv_scan_history", "ic_scan_history"})
    iv, ic = [], []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if m.get("label") == "iv_scan_history":
            iv = _points(m.get("value"), "v", channel)
        elif m.get("label") == "ic_scan_history":
            ic = _points(m.get("value"), "y", channel)
    return sorted(iv), sorted(ic)


def forget_period(host, control_port):
    """After the IV scan changed the measurement period, make the SNSPD counter
    send its own period again the next time it starts."""
    try:
        from qt3utils.hardware.singlequantum import websq_timed_counter as tc
        for key in list(tc._device_period_ms):
            if host in (key if isinstance(key, tuple) else (key,)):
                tc._device_period_ms.pop(key, None)
    except Exception:  # noqa: BLE001
        logger.debug("could not reset the counter's period memory", exc_info=True)
