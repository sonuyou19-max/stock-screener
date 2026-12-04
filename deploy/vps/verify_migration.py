"""Check the new API serves the same data as the old one, before cutover.

Calls every read endpoint that is backed by the data directory on both
APIs and compares the JSON. Run it after copying Railway's /data to the
VPS and before pointing anything at the new API.

  python3 verify_migration.py OLD_URL NEW_URL

  python3 verify_migration.py https://web-production-50eee.up.railway.app \
      http://127.0.0.1:8080

Set UPLOAD_TOKEN in the environment if the API enforces it. Standard
library only. Exits 1 if any data endpoint differs or fails.

Live-price and Kite endpoints are left out: they answer from the market
or the executor, not from disk, so they differ by design.
"""
import json
import os
import sys
import urllib.error
import urllib.request

# Served from the data directory: must match exactly.
DATA_ENDPOINTS = [
    "/portfolio/latest", "/portfolio/live", "/portfolio/picks", "/portfolio/advisory",
    "/portfolio/history", "/performance", "/rebalance/report", "/fiidii", "/signals",
    "/us/portfolio/live", "/us/portfolio/picks", "/us/portfolio/swap", "/us/advisory",
    "/us/performance", "/us/portfolio/history",
    "/swing/live", "/swing/history", "/swing/queue", "/swing/candidates/archive",
    "/swing/us/candidates", "/india/queue",
]
# From disk too, but the response includes values computed from the
# current time (ages, staleness), so a difference is reported, not failed.
TIME_DEPENDENT = ["/portfolio/swap", "/swing/candidates"]


def fetch(base: str, path: str):
    """(http_status, parsed_json). HTTP errors are answers, not failures:
    an endpoint whose file doesn't exist yet returns 404 on both sides."""
    req = urllib.request.Request(base.rstrip("/") + path, headers={"Accept": "application/json"})
    token = os.environ.get("UPLOAD_TOKEN", "")
    if token:
        req.add_header("X-Upload-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, body


def first_difference(a, b, where="") -> str:
    if type(a) is not type(b):
        return f"{where or '(root)'}: {type(a).__name__} vs {type(b).__name__}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                return f"{where}.{k}: only in {'new' if k not in a else 'old'}"
            d = first_difference(a[k], b[k], f"{where}.{k}")
            if d:
                return d
        return ""
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{where or '(root)'}: {len(a)} items vs {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_difference(x, y, f"{where}[{i}]")
            if d:
                return d
        return ""
    return "" if a == b else f"{where or '(root)'}: {a!r} vs {b!r}"


def size(v) -> str:
    return f"{len(v)} items" if isinstance(v, (list, dict)) else type(v).__name__


def compare(old: str, new: str, path: str):
    """('same'|'differs'|'error', detail)"""
    try:
        a = fetch(old, path)
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return "error", f"old: {e}"
    try:
        b = fetch(new, path)
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return "error", f"new: {e}"
    (sa, a), (sb, b) = a, b
    if sa != sb:
        return "differs", f"HTTP {sa} vs {sb}"
    d = first_difference(a, b)
    if d:
        return "differs", d
    return "same", size(a) if sa == 200 else f"HTTP {sa} on both (no data yet)"


def main(argv) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    old, new = argv[1], argv[2]
    failed = 0
    for path in DATA_ENDPOINTS + TIME_DEPENDENT:
        status, detail = compare(old, new, path)
        soft = path in TIME_DEPENDENT
        if status == "same":
            mark = "✅"
        elif status == "differs" and soft:
            mark = "⚠️ "
            detail += "  (time-dependent — check by eye)"
        else:
            mark = "❌"
            failed += 1
        print(f"{mark} {path:30} {status:8} {detail}")
    print()
    print("All data endpoints match." if not failed else
          f"{failed} endpoint(s) differ or failed — do not cut over yet.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
