"""
Measure how the SNSPD (Single Quantum Atlas driver) counts stream really
behaves, to choose the fastest settings for scans.

For a list of measurement periods it sets the period, listens to the counts
stream, and reports: lines per second, the spacing of the driver's own
timestamps, the spacing of arrival times on this PC, and how many lines came
bunched together in one network packet. At the end it puts the period back.

Close QT3 Microscope (or at least stop the scope and scans) first. The WebSQ
web page can stay open, but don't change its period while this runs.

    python -m qt3utils.tools.snspd_stream_check --host 3.3.44.57
    python -m qt3utils.tools.snspd_stream_check --host 3.3.44.57 --periods 50 20 10 5 2 1

Try it without hardware against the fake driver:

    python -m qt3utils.tools.snspd_stream_check --fake
"""

from __future__ import annotations

import argparse
import json
import socket
import statistics
import sys
import time

from qt3utils.hardware.singlequantum.websq_client import CountsReader, websq_request


def _ms(x):
    return f"{1e3 * x:7.2f}"


def current_period(host, port):
    try:
        replies = websq_request(host, port, {"request": "labelProps", "value": "None"}, timeout=5.0)
    except OSError as exc:
        print(f"  could not read the period: {exc}")
        return None
    for r in replies:
        items = r if isinstance(r, list) else [r]
        for it in items:
            if isinstance(it, dict) and it.get("label") == "InptMeasurementPeriod":
                return it.get("value")
    print(f"  (labelProps gave {len(replies)} replies; InptMeasurementPeriod not among them: "
          f"{json.dumps(replies)[:400]})")
    return None


def set_period(host, port, ms):
    return websq_request(host, port, {"command": "SetMeasurementPeriod", "value": int(ms),
                                      "label": "InptMeasurementPeriod"}, timeout=5.0)


def measure(reader, seconds):
    start = reader.last_seq()
    time.sleep(seconds)
    lines = reader.lines_after(start)
    return lines


def report(ms, lines, seconds):
    if len(lines) < 3:
        print(f"{ms:>6g} ms | only {len(lines)} lines in {seconds:.1f} s")
        return
    dev = [b.device_time - a.device_time for a, b in zip(lines, lines[1:])]
    arr = [b.arrival - a.arrival for a, b in zip(lines, lines[1:])]
    bunched = sum(1 for d in arr if d < 0.0005)
    rate = (len(lines) - 1) / (lines[-1].arrival - lines[0].arrival)
    ch1 = [ln.counts[0] for ln in lines]
    print(f"{ms:>6g} ms | {rate:7.1f} lines/s | driver spacing median {_ms(statistics.median(dev))} ms"
          f" | arrival spacing median {_ms(statistics.median(arr))} ms, min {_ms(min(arr))}, max {_ms(max(arr))}"
          f" | bunched {bunched}/{len(arr)} | ch1 mean {statistics.mean(ch1):.1f}/line")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="3.3.44.57")
    ap.add_argument("--counts-port", type=int, default=12345)
    ap.add_argument("--control-port", type=int, default=12000)
    ap.add_argument("--periods", type=float, nargs="+", default=[100, 50, 30, 20, 12, 10, 5, 2, 1],
                    help="measurement periods to try, in ms")
    ap.add_argument("--seconds", type=float, default=2.0, help="listening time per period")
    ap.add_argument("--fake", action="store_true", help="run against a fake driver on this computer")
    args = ap.parse_args(argv)

    fake = None
    if args.fake:
        from qt3utils.tools.fake_websq_server import FakeWebSQ
        fake = FakeWebSQ(counts_port=0, control_port=0, rate=20000).start()
        args.host, args.counts_port, args.control_port = "127.0.0.1", fake.counts_port, fake.control_port

    print(f"SNSPD stream check, {args.host} (counts {args.counts_port}, control {args.control_port})")
    for name, port in (("counts", args.counts_port), ("control", args.control_port), ("web page", 80)):
        try:
            with socket.create_connection((args.host, port), timeout=3.0):
                print(f"  port {port:5d} ({name}): open")
        except OSError as exc:
            print(f"  port {port:5d} ({name}): CLOSED ({exc})")

    original = current_period(args.host, args.control_port)
    print(f"  measurement period now: {original} ms")

    reader = CountsReader(args.host, args.counts_port, stall_timeout=5.0)
    reader.start()
    try:
        first = reader.wait_for(lambda lines: list(lines)[:3] if len(lines) >= 3 else None, timeout=10.0)
        print(f"  first lines: {[(ln.device_time, ln.counts) for ln in first]}")
        print(f"  channels per line: {len(first[0].counts)}")
        print()
        for ms in args.periods:
            set_period(args.host, args.control_port, ms)
            time.sleep(max(0.3, 3 * ms / 1000.0))  # let the old period finish
            report(ms, measure(reader, args.seconds), args.seconds)
    finally:
        if original is not None:
            try:
                set_period(args.host, args.control_port, original)
                print(f"\nPeriod put back to {original} ms.")
            except OSError as exc:
                print(f"\nCould not put the period back to {original} ms: {exc}")
        else:
            print("\nThe original period was unknown, so it was left at the last value tried.")
        reader.close()
        if fake is not None:
            fake.close()
    print("Copy everything above into the thread.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
