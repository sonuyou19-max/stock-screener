"""Rebuild backtest.py input from the swing scanner's own cron log.

The VPS cron appends every nightly scan to ~/kite/swing_scan.log, and
each run prints its full candidate list — all of them, not the top 5
that the Telegram alert carries. That makes the log the most complete
record of what was published before swing_candidates_archive.json
existed (Dec 2026).

Usage:
  venv/bin/python log_to_recs.py ~/kite/swing_scan.log \\
      --from 2026-09-21 --to 2026-11-30 > recs.csv

Per candidate the log prints price, stop, T1 and T2. The entry limit is
not printed; it is always the scan close + MAX_CHASE_PCT (2%), the same
formula swing_scanner.py stores as limit_price.

Rules for which scans count are shared with telegram_to_recs.py: per
date the last run wins, and a scan replaced before the next trading
session (Friday's by Sunday's) is dropped. Trading sessions are
weekdays minus NSE holidays, which are inferred from the Nifty's own
price history unless --holidays is given.
"""
import argparse
import csv
import re
import sys
from datetime import date, datetime, timedelta

from telegram_to_recs import build

MAX_CHASE_PCT = 0.02          # swing_scanner.py: limit = scan close + 2%

HEADER = "SWING SCANNER — INDIA NSE"
DATE_RE = re.compile(r"(\d{1,2} [A-Z][a-z]+ \d{4}),")
REGIME_RE = re.compile(r"Regime:\s*\S*\s*(BULLISH|BEARISH)")
CAND_RE = re.compile(
    r"^\s*\d+\.\s+(?P<ticker>[A-Z0-9&\-]+?)(?:\.NS)?\s+\[(?P<conv>\w+)\]\s+Score:\s*(?P<score>[\d.]+)/100",
    re.M,
)
FIELD_RE = {
    "price": re.compile(r"Price:\s*₹\s*([\d,]+(?:\.\d+)?)"),
    "stop":  re.compile(r"Stop:\s*₹\s*([\d,]+(?:\.\d+)?)"),
    "t1":    re.compile(r"T1:\s*₹\s*([\d,]+(?:\.\d+)?)"),
    "t2":    re.compile(r"T2:\s*₹\s*([\d,]+(?:\.\d+)?)"),
}


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse_log(text: str, log=sys.stderr) -> list:
    """Every scan run in the log, as the alert dicts telegram_to_recs.build() takes."""
    runs = []
    parts = text.split(HEADER)
    for order, seg in enumerate(parts[1:]):
        m = DATE_RE.search(seg[:300])
        if not m:
            print(f"  warn: run #{order + 1} has no date line — skipped", file=log)
            continue
        scan = datetime.strptime(m.group(1), "%d %B %Y").date()
        reg = REGIME_RE.search(seg[:1500])
        regime = reg.group(1).lower() if reg else ""

        cands = list(CAND_RE.finditer(seg))
        recs, broken = [], 0
        for i, c in enumerate(cands):
            end = cands[i + 1].start() if i + 1 < len(cands) else len(seg)
            block = seg[c.end():end]
            vals = {k: rx.search(block) for k, rx in FIELD_RE.items()}
            if not all(vals.values()):
                broken += 1
                continue
            price = _num(vals["price"].group(1))
            recs.append({
                "ticker": c["ticker"] + ".NS",
                "scan_date": scan.isoformat(),
                "limit_price": round(price * (1 + MAX_CHASE_PCT), 2),
                "stop_loss": _num(vals["stop"].group(1)),
                "target1": _num(vals["t1"].group(1)),
                "target2": _num(vals["t2"].group(1)),
                "score": _num(c["score"]),
                "conviction": c["conv"],
                "scan_price": price,
                "regime": regime,
            })
        if broken:
            print(f"  warn: {scan} — {broken} candidate block(s) missing a price, "
                  f"stop or target; left out", file=log)
        runs.append({"scan_date": scan, "manual": False, "ts": f"{order:06d}",
                     "recs": recs, "more": 0, "truncated": False})
    return runs


def infer_holidays(start: date, end: date, log=sys.stderr) -> set:
    """Weekdays in [start, end] on which the Nifty has no daily bar."""
    try:
        import yfinance as yf
        df = yf.Ticker("^NSEI").history(start=start - timedelta(days=7),
                                        end=end + timedelta(days=7))
        traded = {d.date() for d in df.index}
    except Exception as e:
        print(f"  warn: could not fetch Nifty bars to infer holidays ({e}) — "
              f"treating every weekday as a session", file=log)
        return set()
    if not traded:
        print("  warn: no Nifty bars — treating every weekday as a session", file=log)
        return set()
    last = max(traded)
    hol, d = set(), start
    while d <= min(end, last):
        if d.weekday() < 5 and d not in traded:
            hol.add(d)
        d += timedelta(days=1)
    if hol:
        print(f"  holidays        : {', '.join(str(h) for h in sorted(hol))}", file=log)
    return hol


FIELDS = ["ticker", "scan_date", "limit_price", "stop_loss", "target1", "target2",
          "score", "conviction", "scan_price", "regime", "repeat_of", "source"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("logfile", help="the scanner's cron log, e.g. ~/kite/swing_scan.log")
    p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end", required=True)
    p.add_argument("--holidays", default=None,
                   help="comma-separated NSE holidays (YYYY-MM-DD); default: inferred")
    a = p.parse_args(argv)

    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    with open(a.logfile, encoding="utf-8", errors="replace") as f:
        runs = parse_log(f.read())
    in_range = [r for r in runs if start <= r["scan_date"] <= end]
    dup = len(in_range) - len({r["scan_date"] for r in in_range})
    if dup:
        print(f"  note: {dup} date(s) had more than one run — the last run counts", file=sys.stderr)
    holidays = ({date.fromisoformat(h) for h in a.holidays.split(",") if h.strip()}
                if a.holidays is not None else infer_holidays(start, end))
    rows = build(runs, start, end, holidays)
    w = csv.DictWriter(sys.stdout, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)


if __name__ == "__main__":
    main()
