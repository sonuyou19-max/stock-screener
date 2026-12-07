"""Replay what a swing recommendation actually did.

Takes the levels the scanner published — entry limit, stop, T1, T2 — and
walks the real daily bars forward under the rules the system trades by:
enter next session at or below the limit, scale half out at T1, the rest
at T2, stop the remainder, force an exit after SWING_MAX_DAYS.

This is a forward test, not a fitted backtest. The levels were published
before the bars existed, so there is no look-ahead and nothing to tune.

Usage:
  python backtest.py recs.csv            # evaluate a file of recommendations
  python backtest.py recs.csv --verbose  # print the day-by-day walk

recs.csv — one recommendation per line, header required:
  ticker,scan_date,limit_price,stop_loss,target1,target2
  TATAMOTORS.NS,2026-11-03,742.50,690.00,805.00,880.00

scan_date is the evening the scan ran; entry is attempted the NEXT
session, which is what the 9:15 cron does.

Building recs.csv: log_to_recs.py reads the scanner's cron log
(~/kite/swing_scan.log, every nightly scan since June 2026, all
candidates); telegram_to_recs.py reads a Telegram export (top 5 only).
Recommendations whose 10 sessions aren't over yet are reported OPEN and
left out of the totals.
"""
import csv
import sys
from datetime import datetime, timedelta

import pandas as pd
import yfinance as yf

MAX_DAYS = 10          # SWING_MAX_DAYS — force exit after this many sessions
T1_FRACTION = 0.5      # scale out half at target 1


def _fetch(ticker: str, start, end) -> pd.DataFrame:
    df = yf.Ticker(ticker).history(start=start, end=end, auto_adjust=False)
    if df.empty:
        return df
    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    # yfinance sometimes returns a row with no prices (a half-formed
    # current day, a gap in its data). A NaN close made the trade's P&L
    # NaN and every total after it, and NaN highs/lows silently fail every
    # stop and target check. A bar without prices is not a session.
    return df.dropna(subset=["Open", "High", "Low", "Close"])


def simulate(rec: dict, bars: pd.DataFrame, verbose=False) -> dict:
    """Walk the bars under the system's own entry and exit rules.

    Where a single daily bar touches both the stop and a target, the
    stop is taken first. A daily bar cannot say which came first
    intraday, and assuming the good one would flatter every result.
    """
    scan = pd.Timestamp(rec["scan_date"]).normalize()
    fwd = bars[bars.index > scan]
    if fwd.empty:
        return {**rec, "outcome": "NO_DATA", "note": "no sessions after the scan"}

    limit = float(rec["limit_price"])
    day0 = fwd.iloc[0]

    # Entry: the 9:15 cron places a limit order. It fills at the open if
    # the stock opens at or below the limit, or intraday if it trades
    # down to it. A gap above the limit is a skip, not a chase.
    if day0["Open"] <= limit:
        entry = float(day0["Open"])
    elif day0["Low"] <= limit:
        entry = limit
    else:
        return {**rec, "outcome": "GAPPED_AWAY", "entry_date": str(fwd.index[0].date()),
                "note": f"opened {day0['Open']:.2f} above limit {limit:.2f}"}

    stop, t1, t2 = float(rec["stop_loss"]), float(rec["target1"]), float(rec["target2"])
    risk = entry - stop
    if risk <= 0:
        return {**rec, "outcome": "BAD_LEVELS", "note": "stop at or above entry"}

    held = 1.0            # fraction of the position still open
    proceeds = 0.0        # realised, as a fraction of one unit
    t1_done = False
    legs = []

    window = fwd.iloc[:MAX_DAYS]
    for date, bar in window.iterrows():
        if verbose:
            print(f"    {date.date()}  O{bar['Open']:.1f} H{bar['High']:.1f} "
                  f"L{bar['Low']:.1f} C{bar['Close']:.1f}")

        if bar["Low"] <= stop:                       # stop first, always
            proceeds += held * stop
            legs.append((str(date.date()), "STOP_LOSS", stop, held))
            held = 0.0
            break

        if not t1_done and bar["High"] >= t1:
            proceeds += T1_FRACTION * t1
            legs.append((str(date.date()), "TARGET1", t1, T1_FRACTION))
            held -= T1_FRACTION
            t1_done = True

        if held > 0 and bar["High"] >= t2:
            proceeds += held * t2
            legs.append((str(date.date()), "TARGET2", t2, held))
            held = 0.0
            break

    if held > 0 and len(window) < MAX_DAYS:           # its days aren't up yet
        last = float(window.iloc[-1]["Close"])
        marked = (proceeds + held * last) / entry * 100 - 100
        return {**rec, "outcome": "OPEN", "entry_date": str(window.index[0].date()),
                "entry": round(entry, 2), "sessions_held": len(window),
                "note": f"{len(window)} of {MAX_DAYS} sessions so far, "
                        f"{marked:+.2f}% at the last close"}

    if held > 0:                                      # ran out of days
        last = window.iloc[-1]
        proceeds += held * float(last["Close"])
        legs.append((str(window.index[-1].date()), "TIME_EXIT",
                     float(last["Close"]), held))
        held = 0.0

    pnl_pct = (proceeds / entry - 1) * 100
    reasons = [l[1] for l in legs]
    outcome = reasons[0] if len(set(reasons)) == 1 else "SCALED_OUT"

    return {
        **rec,
        "entry_date": str(window.index[0].date()),
        "entry": round(entry, 2),
        "exit_date": legs[-1][0],
        "outcome": outcome,
        "legs": reasons,
        "sessions_held": len(set(l[0] for l in legs)) if legs else 0,
        "pnl_pct": round(pnl_pct, 2),
        "r_multiple": round((proceeds - entry) / risk, 2),
    }


def summarise(results: list) -> str:
    traded = [r for r in results if r.get("r_multiple") is not None]
    still_open = [r for r in results if r.get("outcome") == "OPEN"]
    skipped = [r for r in results if r.get("r_multiple") is None and r.get("outcome") != "OPEN"]
    if not traded:
        return "  No recommendation produced a fill."

    wins = [r for r in traded if r["pnl_pct"] > 0]
    rs = [r["r_multiple"] for r in traded]
    pcts = [r["pnl_pct"] for r in traded]

    out = [
        "",
        "=" * 62,
        "  FORWARD TEST",
        "=" * 62,
        f"  Recommendations : {len(results)}",
        f"  Finished        : {len(traded)}"
        + (f"   (not filled {len(skipped)})" if skipped else "")
        + (f"   (still open {len(still_open)}, left out)" if still_open else ""),
        f"  Win rate        : {len(wins)/len(traded)*100:.1f}%  ({len(wins)}/{len(traded)})",
        f"  Avg return      : {sum(pcts)/len(pcts):+.2f}%",
        f"  Avg R           : {sum(rs)/len(rs):+.2f}",
        f"  Total R         : {sum(rs):+.2f}",
        f"  Best / worst    : {max(pcts):+.2f}%  /  {min(pcts):+.2f}%",
    ]

    # A repeat is the same ticker published again while an earlier signal
    # was still inside its 10-session window. The entry cron skips a
    # ticker it already holds, so these are not separate trades.
    firsts = [r for r in traded if not r.get("repeat_of")]
    if len(firsts) != len(traded) and firsts:
        f_rs = [r["r_multiple"] for r in firsts]
        f_w = len([r for r in firsts if r["pnl_pct"] > 0])
        out.append(f"  First signals   : {len(firsts)} (repeats left out) — win "
                   f"{f_w/len(firsts)*100:.1f}%, avg R {sum(f_rs)/len(f_rs):+.2f}")

    def _group(label, key):
        g = {}
        for r in traded:
            k = r.get(key) or ""
            if k:
                g.setdefault(k, []).append(r)
        if len(g) < 2:
            return
        out.append("")
        out.append(f"  By {label}:")
        for name, group in sorted(g.items()):
            g_rs = [x["r_multiple"] for x in group]
            g_w = len([x for x in group if x["pnl_pct"] > 0])
            out.append(f"    {len(group):>4}  {name:<12} win {g_w/len(group)*100:>5.1f}%  "
                       f"avg R {sum(g_rs)/len(g_rs):+.2f}")
    _group("conviction", "conviction")
    _group("market regime", "regime")

    by = {}
    for r in traded:
        by.setdefault(r["outcome"], []).append(r)
    out.append("")
    out.append("  By outcome:")
    for name, group in sorted(by.items(), key=lambda kv: -len(kv[1])):
        g_rs = [x["r_multiple"] for x in group]
        g_w = len([x for x in group if x["pnl_pct"] > 0])
        out.append(f"    {len(group):>3}  {name:<12} win {g_w/len(group)*100:>5.1f}%  "
                   f"avg R {sum(g_rs)/len(g_rs):+.2f}")
    if skipped:
        out.append("")
        kinds = {}
        for r in skipped:
            kinds[r["outcome"]] = kinds.get(r["outcome"], 0) + 1
        out.append("  Not filled: " + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())))

    out.append("")
    out.append(f"  Expectancy: {sum(rs)/len(rs):+.2f}R per trade over {len(traded)} trades.")
    if len(traded) < 20:
        out.append(f"  ⚠️  {len(traded)} trades is far too few to be conclusive — "
                   f"treat this as description, not evidence.")
    out.append("=" * 62)
    return "\n".join(out)


def main(path: str, verbose=False):
    with open(path) as f:
        recs = [dict(r) for r in csv.DictReader(f)]
    if not recs:
        print("No rows in that file."); return

    print(f"=== Forward test — {len(recs)} recommendation(s) ===\n")
    # One download per ticker covering all its scans, not one per row:
    # months of scans repeat the same tickers often.
    spans = {}
    for rec in recs:
        scan = pd.Timestamp(rec["scan_date"]).normalize()
        lo, hi = spans.get(rec["ticker"], (scan, scan))
        spans[rec["ticker"]] = (min(lo, scan), max(hi, scan))
    cache = {}
    results = []
    for rec in recs:
        scan = pd.Timestamp(rec["scan_date"]).normalize()
        if rec["ticker"] not in cache:
            lo, hi = spans[rec["ticker"]]
            cache[rec["ticker"]] = _fetch(rec["ticker"], lo - timedelta(days=5),
                                          hi + timedelta(days=40))
        full = cache[rec["ticker"]]
        bars = (full[(full.index >= scan - timedelta(days=5)) &
                     (full.index <= scan + timedelta(days=40))]
                if not full.empty else full)
        if bars.empty:
            results.append({**rec, "outcome": "NO_DATA", "note": "no price history"})
            print(f"  {rec['ticker']:<16} NO DATA")
            continue
        if verbose:
            print(f"  {rec['ticker']} — bars from {rec['scan_date']}:")
        r = simulate(rec, bars, verbose=verbose)
        results.append(r)
        if r.get("r_multiple") is not None:
            print(f"  {r['ticker']:<16} {r['outcome']:<12} "
                  f"{r['pnl_pct']:+7.2f}%  {r['r_multiple']:+5.2f}R  "
                  f"({r['entry_date']} → {r['exit_date']})")
        else:
            print(f"  {r['ticker']:<16} {r['outcome']:<12} {r.get('note','')}")

    print(summarise(results))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    main(sys.argv[1], verbose="--verbose" in sys.argv)
