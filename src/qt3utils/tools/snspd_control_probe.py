"""
List everything the SNSPD driver (Single Quantum WebSQ) reports on its control
port, to see whether it gives temperature, pressure, cryostat or compressor data.

READ-ONLY: it only sends {"request": ...} messages (the same kind the driver's
web page sends to read values). It never sends a "command", so no setting changes.

    python -m qt3utils.tools.snspd_control_probe --host 3.3.44.57

What it does:
  1. Sends {"request": "labelProps"} and prints every label and value it returns.
  2. Reads the driver web page's script (http://<host>/static/js/websq.js and the
     other scripts on the page, read-only GETs) and collects every request name
     and label in it, plus a short list of likely names (Temperature, Pressure, ...).
  3. Asks the control port for each request name, one at a time, and prints the reply.
  4. Prints a summary of anything that mentions temperature, pressure, cryo,
     compressor, vacuum, kelvin or mbar.

Everything printed is also saved to M:\\pc-commands\\snspd_control_probe.txt
(change with --save, or --save "" to skip).
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import time
import urllib.parse
import urllib.request

from qt3utils.hardware.singlequantum.websq_client import ETB

INTEREST = re.compile(r"temp|press|cryo|compress|vacuum|kelvin|mbar|torr|stage|cool|helium", re.I)
WRITE_LIKE = re.compile(r"^(set|start|stop|enable|disable|reset|shutdown|reboot|restart|write|save|"
                        r"delete|clear|load|apply|calibrat|change|turn|switch|logout|login)", re.I)

# Names worth asking even if the page script doesn't mention them.
GUESSES = [
    "labelProps", "pong", "SoftwareVersion", "NumberOfDetectors", "DeviceName", "SystemName",
    "Temperature", "Temperatures", "CryostatTemperature", "StageTemperature", "Temp",
    "Pressure", "Pressures", "CryostatPressure", "CompressorPressure", "HeliumPressure",
    "Compressor", "CompressorStatus", "Cryostat", "CryostatStatus", "CryostatInfo",
    "Status", "SystemStatus", "Info", "SystemInfo", "Sensors", "Housekeeping", "Monitor",
    "DetectorBias", "BiasCurrent", "TriggerLevel", "DetectorEnable", "MeasurementPeriod",
]

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # lab LAN: no proxy


class Out:
    def __init__(self):
        self.lines = []

    def __call__(self, *parts):
        s = " ".join(str(p) for p in parts)
        print(s)
        self.lines.append(s)


def ask(host, port, payload, timeout):
    """One JSON message on the control port; return the raw reply text (until ETB or timeout)."""
    data = b""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(payload) + "\n").encode())
        end = time.monotonic() + timeout
        try:
            while ETB not in data and time.monotonic() < end:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
    return data.split(ETB)[0].decode("utf-8", errors="replace").strip()


def flatten(obj, prefix=""):
    """Yield (path, value) for every leaf in a JSON object."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from flatten(v, f"{prefix}[{i}]")
    else:
        yield prefix, obj


def page_names(host, out):
    """Request names and labels found in the driver web page's scripts."""
    base = f"http://{host}/"
    texts = []
    urls = [base, urllib.parse.urljoin(base, "static/js/websq.js"), urllib.parse.urljoin(base, "static/js/plot.js")]
    seen = set()
    while urls:
        url = urls.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            with OPENER.open(url, timeout=8) as r:
                text = r.read().decode("utf-8", errors="replace")
        except Exception as exc:
            out(f"  GET {url}: {exc}")
            continue
        out(f"  GET {url}: {len(text)} bytes")
        texts.append(text)
        if url == base:
            for ref in re.findall(r"""src\s*=\s*["']([^"'#]+\.js)""", text, re.I):
                u = urllib.parse.urljoin(base, ref)
                if urllib.parse.urlparse(u).netloc == urllib.parse.urlparse(base).netloc and \
                        not re.search(r"jquery|bootstrap|plotly|chart|d3|highcharts|reconnecting", u, re.I):
                    urls.append(u)
    text = "\n".join(texts)
    requests = re.findall(r"""["']?request["']?\s*:\s*["']([A-Za-z0-9_]+)["']""", text)
    labels = re.findall(r"""["']?label["']?\s*[:=]+\s*["']([A-Za-z0-9_]+)["']""", text)
    commands = re.findall(r"""["']?command["']?\s*:\s*["']([A-Za-z0-9_]+)["']""", text)
    snippets = []
    for m in INTEREST.finditer(text):
        a, b = max(0, m.start() - 70), min(len(text), m.end() + 70)
        snippets.append(text[a:b].replace("\n", " ").replace("\r", " "))
        if len(snippets) >= 30:
            break
    return list(dict.fromkeys(requests)), list(dict.fromkeys(labels)), list(dict.fromkeys(commands)), snippets


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="3.3.44.57")
    ap.add_argument("--port", type=int, default=12000)
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--no-web", action="store_true", help="don't read the web page scripts")
    ap.add_argument("--save", default=r"M:\pc-commands\snspd_control_probe.txt")
    args = ap.parse_args(argv)
    out = Out()
    out(f"SNSPD control port probe (read-only) -> {args.host}:{args.port}, {time.strftime('%Y-%m-%d %H:%M:%S')}")

    out("\n--- 1. labelProps ---")
    hits = []
    try:
        raw = ask(args.host, args.port, {"request": "labelProps", "value": "None"}, args.timeout)
        try:
            obj = json.loads(raw)
            for path, val in flatten(obj):
                out(f"  {path} = {val!r}")
                if INTEREST.search(f"{path} {val}"):
                    hits.append(f"labelProps {path} = {val!r}")
        except ValueError:
            out(f"  (not JSON) {raw[:2000]}")
    except OSError as exc:
        out(f"  FAILED: {exc}")
        out("  Is the driver on and is port 12000 reachable? Stopping.")
        return 1

    names = list(GUESSES)
    if not args.no_web:
        out("\n--- 2. Names in the driver web page ---")
        reqs, labels, cmds, snippets = page_names(args.host, out)
        out(f"  requests in page: {reqs}")
        out(f"  labels in page:   {labels}")
        out(f"  commands in page (NOT sent): {cmds}")
        for s in snippets:
            out(f"    | {s}")
        names = list(dict.fromkeys(reqs + labels + names))

    out("\n--- 3. Asking each request name ---")
    for name in names:
        if name == "labelProps":
            continue
        if WRITE_LIKE.match(name):
            out(f"  {name}: skipped (looks like it could change something)")
            continue
        try:
            raw = ask(args.host, args.port, {"request": name}, args.timeout)
        except OSError as exc:
            out(f"  {name}: {exc}")
            continue
        shown = raw if len(raw) <= 600 else raw[:600] + " ...(cut)"
        out(f"  {name}: {shown or '(no reply)'}")
        if raw and INTEREST.search(raw):
            hits.append(f"{name}: {raw[:300]}")
        time.sleep(0.05)

    out("\n--- 4. Anything about temperature / pressure / cryostat ---")
    if hits:
        for h in hits:
            out(f"  {h}")
    else:
        out("  nothing found")
    if args.save:
        try:
            with open(args.save, "w", encoding="utf-8") as f:
                f.write("\n".join(out.lines) + "\n")
            print(f"\nSaved to {args.save}")
        except OSError as exc:
            print(f"\nCould not save to {args.save}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
