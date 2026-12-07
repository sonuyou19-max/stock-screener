# CLAUDE.md

Personal equity-advisor system: scans Indian and US equities, scores
candidates, places orders through Zerodha, and manages exits. It trades
real money. Changes that affect order placement, stop placement or
position records deserve a test before they ship.

## Three products

| | Universe | Horizon | Execution |
|---|---|---|---|
| **India swing** | Nifty Total Market 750 + Microcap 250 | ≤10 trading days | automated via Zerodha |
| **India monthly** | Nifty 500 | rebalanced monthly | automated via Zerodha |
| **US swing** | S&P 500 | ~2 weeks | **manual** — the app only recommends |

## Where things run

- **Oracle VPS** (`ubuntu@kite-vnci`, `~/kite`) — Always Free `E2.1.Micro`:
  **956 MB RAM**, 2 vCPU, 2 GB swap. Runs everything:
  - `kite_executor.py` (Flask, `127.0.0.1:5001`, `kite-executor.service`)
  - `api.py` under gunicorn (`equity-api.service`), on `127.0.0.1:8080`
    for cron scripts and `127.0.0.1:8081` for the public
  - every cron job

  Memory is the binding constraint; the swing scanner was being
  OOM-killed before swap was added. With the API on the box, the nightly
  scan still left ~350 MB free and used ~150 MB of swap.
- **Tailscale Funnel** — makes the API public at
  `https://kite-vnci.tail3f6ec0.ts.net`, forwarding to port 8081. No
  domain and no open inbound port.
- **Cloudflare Pages** — `index.html`, the dashboard. Calls the API from
  the browser, so the API must stay publicly reachable.

`index.html` has the API URL hardcoded (`const API=`, the Funnel URL);
it must be updated and Pages redeployed if the API moves.

Railway ran the API and 10 crons until Dec 2026. It is deleted and
billing is cancelled. The runbook for the move is `deploy/vps/README.md`.
A final copy of Railway's `/data` is `~/railway_final_backup.tgz.b64` on
the VPS, with a second copy on the owner's laptop.

## Key scripts

**Scanning** — `swing_scanner.py` (India), `swing_scanner_us.py`,
`screener.py` (India monthly), `screener_us.py`, `nse_universe.py`,
`sp500_universe.py`

**Execution** — `kite_executor.py` (VPS-side Zerodha proxy),
`swing_entry.py`, `india_entry.py`, `swing_cancel.py`, `india_cancel.py`,
`trailing_stop.py`

**Monitoring** — `swing_alerter.py` (exits, GTT arming), `alerter.py`,
`tracker.py`, `tracker_us.py`

**Analysis** — `swing_attribution.py`, `ai_attribution.py`,
`ai_redteam.py`, `backtest.py`

**Shared** — `tg.py` (Telegram), `env_guard.py` (config checks),
`ai_common.py`

## Cron (VPS, UTC)

```
15 3   * * *    token_refresh.py          # Kite access token
52 3   * * 1-5  run_india_entry.sh        # 09:22 IST
50 3   * * 1-5  run_swing_entry.sh
30 8   * * 1-5  run_swing_cancel.sh
0  9   * * 1-5  run_trailing_stop.sh
45 9   * * 1-5  run_india_cancel.sh
*/30 3-10 * * 1-5  run_swing_alerter.sh   # market hours
30 17  * * 0-5  run_swing_scanner.sh      # 23:00 IST
30 22  * * 1-5  run_swing_scanner_us.sh
```

plus the ten jobs moved from Railway, listed in `deploy/vps/crontab.txt`
(tracker, rebalancer, sentiment, FII collector, US news and synthesis,
policy scraper, and the monthly screeners on the 3rd).

Every job goes through a wrapper that does
`set -a; source ~/kite/.env; set +a` and then calls
`venv/bin/python`. The older jobs use their own `run_*.sh`; the moved
ones use `deploy/vps/run_job.sh`, which logs to `~/kite/logs/`, alerts
Telegram on failure, and with `--heavy` holds a lock so two scanners
never run at once. **Bare `python3` is the system interpreter and lacks
the dependencies** — a manual run must use a wrapper or the venv.

## Swing trading rules

Composite score 0–100 from seven weighted signals (momentum .20,
volume .20, macd .15, sentiment .15, rsi .10, bollinger .10, fii .10).

- Floor **62** bullish / **72** bearish (Nifty vs its own 50-DMA)
- Max **10** candidates, **3** per sector
- Hard gates: above own 50-DMA, 20-DMA rising, ≤10% above 20-DMA,
  price ≥ ₹50, liquidity (3 lakh shares + ₹5 cr/day; microcaps 5 lakh +
  ₹10 cr + ₹100)
- Entry: limit at scan close **+2%**. Gaps above that are skipped, not chased.
- Stop: the wider of **2.0×ATR** and the 5-day swing low, capped at 10%
- Targets: **2.5×ATR** (sell half) and **5.0×ATR** (sell rest), clamped
  to 4–12% and 7–25% of entry
- Force exit after **10** trading days

Targets are ATR-scaled deliberately. They were fixed at +7%/+12% until
Sept 2026, which made R/R decay as volatility rose and systematically
rejected the highest-scoring setups for being volatile.

## Things that have bitten us

- **NSE tickers contain `&`** — M&M, J&KBANK, ARE&M, GVT&D. Unencoded in
  a query string the symbol truncates at the `&`; unescaped in Telegram
  HTML the message is rejected with a 400. Use `_q()` in `api.py` and
  `tg.esc()` in `tg.py`.
- **`.env` is read with `source`**, so values are shell-expanded. Quote
  anything containing `$`, spaces or `!` — write it as
  `printf "KEY='%s'\n" "$VALUE"`, never unquoted.
- **Config read with `os.environ[...]` at import** kills a cron script
  before it can report anything. Use `env_guard.require_env()`.
- **Telegram failures are silent** — they print to a cron log nobody
  reads. `tg.send()` retries as plain text on a parse error.
- **Closed trades are fills, not positions.** A stop can fill in two
  tranches and a scale-out exits on two days. `aggregate_fills()` in
  `swing_attribution.py` collapses them; counting rows double-counts.
- **`swing_candidates.json` is overwritten nightly.** Past
  recommendations survive only in `swing_candidates_archive.json` (added
  Dec 2026) and in Telegram history before that. Every stock that
  cleared the hard gates, picked or not, is saved per night to
  `$DATA_DIR/swing_pool/<date>.csv` (from Dec 2026) — the baseline the
  top 10 must beat; `backtest.py` replays those files directly.
- **A wrapper that `export`s a variable beats `.env`.** Nine `run_*.sh`
  exported `API_URL` pointing at Railway, so after the move the swing
  scanner and AI jobs kept writing there while `.env` said localhost.
  Keep settings in `.env` only.
- **Zerodha blocks scripted login.** `token_refresh.py` drives
  undocumented endpoints and Zerodha's position is that the daily login
  must be manual.

## Testing

No test framework. Tests are standalone Python scripts that stub
`_vps_get`/`_vps_post`, `yfinance` and `urllib`, print `✅`/`❌` per
assertion, and exit non-zero on failure. They live outside the repo, in
the session scratchpad. Write one for anything touching orders, stops or
trade records, and cover the failure direction as well as the happy path
— suppressing a real partial exit is as bad as recording a duplicate.

## State as of Dec 2026

- **Kite Connect has lapsed** (`Invalid api_key`). No orders, no GTTs, no
  exit sync. The scanner falls back to yfinance automatically — scores are
  slightly approximate because thresholds were tuned on Zerodha data.
  Reinstating costs ₹500/month.
  Before reinstating: rotate `EXECUTOR_SECRET` and `KITE_API_SECRET`
  (both were exposed), and set the redirect and postback URLs in the
  Zerodha developer console to `https://kite-vnci.tail3f6ec0.ts.net/kite/callback`
  and `/kite/postback`; they still name the deleted Railway domain.
- **Executor port 5001 is firewalled shut** after a credential exposure,
  and listens on 127.0.0.1 only. It never needs exposing: the API calls
  it over loopback.
- **The dashboard PIN is `UPLOAD_TOKEN`**, and it guards real order
  placement. Ten wrong guesses on the public port (8081) lock it for
  15 min; cron scripts use 8080, which is never locked. Keep it long anyway.
- **Pending:** a VPS reboot for a kernel update, and a first look at the
  monthly jobs on the VPS (1 and 3 Jan).
- **Track record is 8 closed positions, −₹2,546** — all predating the
  ATR-target change, and far too few to judge. `backtest.py` replays
  published recommendations against real bars.
- **No position sizing.** Quantity is typed by hand, while stops now
  range 3–10%, so risk per trade varies by 3×.
