"""
Find out how the SNSPD driver's web page (http://<host>/) gets its counts.

It reads the page and the scripts it loads (same host only, read-only GETs),
then prints the page title, every script/link, and short snippets around
anything that looks like a data connection: WebSocket, socket.io, ws://,
fetch/XHR calls, /api, counts, ports. Nothing is changed on the driver.

    python -m qt3utils.tools.snspd_web_probe --host 3.3.44.57

It also saves everything it downloaded to a folder (default
M:\\pc-commands\\websq_page) so it can be looked at later.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import urllib.parse
import urllib.request

KEYS = re.compile(r"WebSocket|socket\.io|io\(|ws://|wss://|fetch\(|XMLHttpRequest|\$\.(get|post|ajax|getJSON)|"
                  r"/api|counts|Counts|12345|12000|emit\(|\.on\(['\"]|EventSource|setInterval|"
                  r"MeasurementPeriod|url\s*[:=]", re.I)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # lab LAN: no proxy


def get(url, timeout=10):
    with OPENER.open(url, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def snippets(text, limit=60, width=90):
    out, last_end = [], -1
    for m in KEYS.finditer(text):
        if m.start() < last_end:
            continue
        a, b = max(0, m.start() - width), min(len(text), m.end() + width)
        out.append(text[a:b].replace("\n", " ").replace("\r", " "))
        last_end = b
        if len(out) >= limit:
            out.append("... (more matches cut)")
            break
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="3.3.44.57")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--save", default=r"M:\pc-commands\websq_page")
    args = ap.parse_args(argv)
    base = f"http://{args.host}:{args.port}/"
    try:
        os.makedirs(args.save, exist_ok=True)
    except OSError:
        args.save = None

    status, headers, body = get(base)
    html = body.decode("utf-8", errors="replace")
    print(f"GET {base}: {status}, Server: {headers.get('Server')}, {len(body)} bytes")
    t = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
    print(f"  title: {t.group(1).strip() if t else None}")
    refs = re.findall(r"""(?:src|href)\s*=\s*["']([^"'#]+)["']""", html, re.I)
    print(f"  links: {refs[:40]}")
    for s in snippets(html):
        print(f"    | {s}")
    if args.save:
        open(os.path.join(args.save, "index.html"), "wb").write(body)

    seen = set()
    for ref in refs:
        url = urllib.parse.urljoin(base, ref)
        if urllib.parse.urlparse(url).netloc != urllib.parse.urlparse(base).netloc or url in seen:
            continue
        if not re.search(r"\.js(\?|$)", url, re.I):
            continue
        seen.add(url)
        try:
            status, headers, body = get(url)
        except Exception as exc:
            print(f"\nGET {url}: FAILED {exc!r}")
            continue
        text = body.decode("utf-8", errors="replace")
        print(f"\nGET {url}: {status}, {len(body)} bytes")
        if re.search(r"jquery|bootstrap|plotly|chart\.?js|d3\.v|highcharts", url, re.I) and len(body) > 50000:
            print("  (library, skipped)")
            continue
        for s in snippets(text):
            print(f"    | {s}")
        if args.save:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", urllib.parse.urlparse(url).path.strip("/")) or "script.js"
            open(os.path.join(args.save, name), "wb").write(body)

    for path in ("/socket.io/?EIO=4&transport=polling", "/socket.io/?EIO=3&transport=polling", "/counts", "/api"):
        try:
            status, headers, body = get(base.rstrip("/") + path, timeout=5)
            print(f"\nGET {path}: {status} {body[:200]!r}")
        except Exception as exc:
            print(f"\nGET {path}: {exc}")
    if args.save:
        print(f"\nSaved the page and scripts in {args.save}")
    print("Copy everything above into the thread.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
