"""
Look at the SNSPD driver's newer WebSQ interface on port 80 (what the WebSQ
web page uses): the JSON-RPC settings at http://<host>/api and the counts
websocket ws://<host>/counts. Reports how often counts arrive, whether
consecutive records leave gaps in time, and the counts per ms.

    python -m qt3utils.tools.snspd_ws_check --host 3.3.44.57

By default it only reads. With --int-times it also tries those integration
times (ms, 10 ms steps) through setSettings and then puts the original back.

    python -m qt3utils.tools.snspd_ws_check --host 3.3.44.57 --int-times 10 20 50 100
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict

from qt3utils.hardware.singlequantum.websq_ws import CountsWebSocket, parse_records, rpc


def short(obj, n=600):
    text = json.dumps(obj, default=str)
    return text if len(text) <= n else text[:n] + f"... ({len(text)} chars)"


def listen(host, port, seconds):
    ws = CountsWebSocket(host, port)
    status = ws.connect()
    frames = []
    t_end = time.perf_counter() + seconds
    try:
        for payload in ws.frames():
            now = time.perf_counter()
            frames.append((now, payload))
            if now >= t_end:
                break
    finally:
        ws.close()
    return status, frames


def report(label, frames):
    if not frames:
        print(f"{label}: no frames")
        return
    by_rank = defaultdict(list)
    sizes = []
    for arrival, payload in frames:
        recs = parse_records(payload)
        sizes.append((len(payload), len(recs)))
        for r in recs:
            by_rank[r.rank].append((arrival, r))
    span = frames[-1][0] - frames[0][0]
    print(f"{label}: {len(frames)} frames in {span:.2f} s ({(len(frames) - 1) / span if span else 0:.1f}/s), "
          f"bytes/records per frame {sorted(set(sizes))[:5]}")
    for rank in sorted(by_rank):
        rows = by_rank[rank]
        recs = [r for _, r in rows]
        if not any(r.counts for r in recs) and rank != recs[0].rank:
            continue
        dt = [b.time - a.time for a, b in zip(recs, recs[1:])]
        da = [b[0] - a[0] for a, b in zip(rows, rows[1:])]
        it = statistics.median(r.int_time_ms for r in recs)
        mean_c = statistics.mean(r.counts for r in recs)
        line = (f"   rank {rank:2d}: {len(recs)} records, intTime {it:g} ms, counts mean {mean_c:.1f} "
                f"({mean_c / it if it else 0:.2f}/ms)")
        if dt:
            line += (f", time spacing median {statistics.median(dt):.4g} (min {min(dt):.4g}, max {max(dt):.4g})"
                     f", arrival spacing median {1e3 * statistics.median(da):.1f} ms")
        line += f", status {recs[-1].cu_status}, bias {recs[-1].bias_i:.3g}, mon {recs[-1].monitor_v:.3g}"
        print(line)


def raw(host, port, path, seconds):
    """Print the first messages a websocket sends, and how often they come."""
    print(f"Websocket ws://{host}:{port}{path}")
    ws = CountsWebSocket(host, port, path=path)
    print(f"  {ws.connect()}")
    t0 = time.perf_counter()
    times, kinds = [], defaultdict(int)
    try:
        for payload in ws.frames():
            now = time.perf_counter() - t0
            times.append(now)
            try:
                text = payload.decode("utf-8")
                msg = json.loads(text)
                kind = msg.get("type") or msg.get("cmd") or msg.get("label") or msg.get("command") \
                    if isinstance(msg, dict) else type(msg).__name__
            except (UnicodeDecodeError, ValueError):
                text, kind = f"<{len(payload)} binary bytes> {payload[:64].hex()}", "binary"
            kinds[str(kind)] += 1
            if len(times) <= 25:
                print(f"  {1e3 * now:8.1f} ms  {text[:400]}")
            if now >= seconds:
                break
    finally:
        ws.close()
    if len(times) > 1:
        dt = [b - a for a, b in zip(times, times[1:])]
        print(f"  {len(times)} messages in {times[-1]:.2f} s, spacing median {1e3 * statistics.median(dt):.1f} ms")
    print(f"  message kinds: {dict(kinds)}")
    print("Copy everything above into the thread.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="3.3.44.57")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--raw-path", default=None,
                    help="only connect to this websocket path (e.g. /websocket) and print what it sends")
    ap.add_argument("--int-times", type=int, nargs="*", default=[], help="integration times to try, ms")
    args = ap.parse_args(argv)

    if args.raw_path:
        return raw(args.host, args.port, args.raw_path, args.seconds)
    print(f"WebSQ websocket check, {args.host}:{args.port}")
    settings = None
    for method in ("getBackend", "getSettings", "getDevices"):
        try:
            result = rpc(args.host, method, port=args.port)
            print(f"  {method}: {short(result)}")
            if method == "getSettings":
                settings = result
        except Exception as exc:
            print(f"  {method}: FAILED {exc!r}")

    try:
        status, frames = listen(args.host, args.port, args.seconds)
    except Exception as exc:
        print(f"  counts websocket: FAILED {exc!r}")
        return 1
    print(f"  counts websocket: {status}")
    if frames:
        recs = parse_records(frames[0][1])
        print(f"  first frame: {len(frames[0][1])} bytes, records: {[tuple(r) for r in recs[:3]]}")
    report("  as found", frames)

    original = None
    if isinstance(settings, dict):
        original = (settings.get("backend") or {}).get("intTime")
    if args.int_times:
        if original is None:
            print("\nCould not read the current intTime from getSettings, so no settings were changed.")
        else:
            try:
                for ms in args.int_times:
                    rpc(args.host, "setSettings", port=args.port, backend={"intTime": int(ms)})
                    time.sleep(0.5)
                    _, frames = listen(args.host, args.port, args.seconds)
                    report(f"  intTime {ms} ms", frames)
            finally:
                rpc(args.host, "setSettings", port=args.port, backend={"intTime": original})
                print(f"\nintTime put back to {original} ms.")
    print("Copy everything above into the thread.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
