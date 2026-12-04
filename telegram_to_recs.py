"""Rebuild backtest.py input from a Telegram chat export.

swing_candidates.json is overwritten nightly and the archive only starts
in Dec 2026, so for anything earlier the Telegram scan alerts are the
only record of what was published. This turns a Telegram Desktop export
(Settings → Advanced → Export chat history, format: JSON) into the CSV
that backtest.py reads.

Usage:
  python telegram_to_recs.py result.json --from 2026-11-01 --to 2026-11-30 \
      [--holidays 2026-11-09,2026-11-24] [--include-manual] > recs_nov.csv

Rules, chosen to mirror what the entry cron would actually have seen:
  - Only "Swing Candidates — DD Mon YYYY" alerts are read; the date in
    the header is the scan_date.
  - Per date, the latest scheduled alert is used. Dashboard ("Manual
    run") alerts are priced intraday, so a date with only a manual run
    is skipped unless --include-manual.
  - A scan is marked superseded when a later scan ran before the next
    trading session (Friday's scan is replaced by Sunday's, a pre-holiday
    scan by the next night's). The entry cron never saw those, so they
    are left out of the CSV and counted on stderr. Trading sessions are
    weekdays minus --holidays.
  - repeat_of names the earlier scan_date when the same ticker was
    published within the previous MAX_DAYS sessions. The entry cron
    skips a ticker it already holds, so those rows may not be separate
    trades. They are kept; filter on the column to compare.

Known gap: the alert lists only the top 5 candidates ("...and N more on
dashboard"). Ranks 6–10 are not recoverable from Telegram.
"""
import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta

MAX_DAYS = 10

HEADER_RE = re.compile(r"Swing Candidates\s*[—-]\s*(\d{1,2} \w{3} \d{4})")
# One candidate block. Asterisks are optional: the export renders Markdown
# bold as entities, so the plain text normally carries none.
CAND_RE = re.compile(
    r"\*?\d+\.\s+(?P<ticker>[A-Z0-9&\-]+)\*?\s+\[(?P<conv>\w+)\]\s+Score:\s*(?P<score>[\d.]+)/100\s*"
    r"Price:\s*₹(?P<price>[\d,.]+)\s*\|\s*Enter\s*≤\s*₹(?P<limit>[\d,.]+).*?"
    r"Stop:\s*₹(?P<stop>[\d,.]+).*?"
    r"T1:\s*₹(?P<t1>[\d,.]+).*?"
    r"T2:\s*₹(?P<t2>[\d,.]+)",
    re.S,
)
MORE_RE = re.compile(r"and (\d+) more on dashboard")


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _text(msg: dict) -> str:
    """Flatten a Telegram export message's text (str or entity list)."""
    t = msg.get("text", "")
    if isinstance(t, str):
        return t
    return "".join(p if isinstance(p, str) else p.get("text", "") for p in t)


def _is_session(d: date, holidays: set) -> bool:
    return d.weekday() < 5 and d not in holidays


def _next_session(d: date, holidays: set) -> date:
    d += timedelta(days=1)
    while not _is_session(d, holidays):
        d += timedelta(days=1)
    return d


def _sessions_between(a: date, b: date, holidays: set) -> int:
    """Trading sessions in (a, b]."""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += _is_session(d, holidays)
    return n


def parse_alerts(export: dict) -> list:
    """Every swing-candidate alert in the export: (scan_date, manual, msg_ts, recs, more)."""
    alerts = []
    for m in export.get("messages", []):
        if m.get("type") != "message":
            continue
        text = _text(m)
        h = HEADER_RE.search(text)
        if not h:
            continue
        scan = datetime.strptime(h.group(1), "%d %b %Y").date()
        recs = []
        for c in CAND_RE.finditer(text):
            recs.append({
                "ticker": c["ticker"] + ".NS",
                "scan_date": scan.isoformat(),
                "limit_price": _num(c["limit"]),
                "stop_loss": _num(c["stop"]),
                "target1": _num(c["t1"]),
                "target2": _num(c["t2"]),
                "score": _num(c["score"]),
                "conviction": c["conv"],
                "scan_price": _num(c["price"]),
            })
        blocks = len(re.findall(r"Score:\s*[\d.]+/100", text))
        if blocks != len(recs):
            print(f"  warn: {scan} alert has {blocks} candidates but only {len(recs)} "
                  f"parsed — check the message format", file=sys.stderr)
        more = MORE_RE.search(text)
        alerts.append({
            "scan_date": scan,
            "manual": "Manual run" in text,
            "ts": m.get("date", ""),
            "recs": recs,
            "more": int(more.group(1)) if more else 0,
            "truncated": "(truncated)" in text,
        })
    return alerts


def build(alerts: list, start: date, end: date, holidays: set,
          include_manual=False, log=sys.stderr) -> list:
    alerts = [a for a in alerts if start <= a["scan_date"] <= end]

    # One alert per scan date: the latest scheduled run; a manual-only
    # date (intraday prices, not a close) only with include_manual.
    by_date, manual_only = {}, {}
    for a in sorted(alerts, key=lambda a: a["ts"]):
        (manual_only if a["manual"] else by_date)[a["scan_date"]] = a
    for d, a in manual_only.items():
        if d in by_date:
            continue
        if include_manual:
            by_date[d] = a
        else:
            print(f"  note: {d} has only a manual-run alert — skipped "
                  f"(--include-manual to keep it)", file=log)

    dates = sorted(by_date)
    rows, superseded, unseen = [], [], 0
    last_seen = {}   # ticker -> scan_date it was last published
    for i, d in enumerate(dates):
        a = by_date[d]
        nxt = _next_session(d, holidays)
        if i + 1 < len(dates) and dates[i + 1] < nxt:
            superseded.append(d)
            continue
        unseen += a["more"]
        if a["truncated"]:
            print(f"  warn: {d} alert was truncated — candidates may be missing", file=log)
        if not a["recs"]:
            continue
        for r in a["recs"]:
            prev = last_seen.get(r["ticker"])
            r["repeat_of"] = (prev.isoformat() if prev and
                              _sessions_between(prev, d, holidays) <= MAX_DAYS else "")
            r["source"] = "manual" if a["manual"] else "scheduled"
            last_seen[r["ticker"]] = d
            rows.append(r)

    print(f"  alerts in range : {len(alerts)}  ({len(by_date)} distinct scan dates)", file=log)
    if superseded:
        print(f"  superseded      : {len(superseded)} scans replaced before the next "
              f"session ({', '.join(str(s) for s in superseded)})", file=log)
    print(f"  recommendations : {len(rows)}  "
          f"({sum(1 for r in rows if r['repeat_of'])} repeat a ticker still in its window)",
          file=log)
    if unseen:
        print(f"  not recoverable : {unseen} candidates ranked 6+ were only on the "
              f"dashboard", file=log)
    return rows


FIELDS = ["ticker", "scan_date", "limit_price", "stop_loss", "target1", "target2",
          "score", "conviction", "scan_price", "repeat_of", "source"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("export", help="Telegram Desktop JSON export (result.json)")
    p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end", required=True)
    p.add_argument("--holidays", default="", help="comma-separated NSE holidays, YYYY-MM-DD")
    p.add_argument("--include-manual", action="store_true")
    a = p.parse_args(argv)

    with open(a.export, encoding="utf-8") as f:
        export = json.load(f)
    holidays = {date.fromisoformat(h) for h in a.holidays.split(",") if h.strip()}
    rows = build(parse_alerts(export), date.fromisoformat(a.start),
                 date.fromisoformat(a.end), holidays, a.include_manual)
    w = csv.DictWriter(sys.stdout, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)


if __name__ == "__main__":
    main()
