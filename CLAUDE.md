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
  **956 MB RAM**, 2 vCPU, 2 GB swap. Runs `kite_executor.py` (Flask, port
  5001) plus most crons. Memory is the binding constraint here; the swing
  scanner was being OOM-killed before swap was added.
- **Railway** — `api.py` behind gunicorn, plus ~10 cron services.
  **Being retired.**
- **Cloudflare Pages** — `index.html`, the dashboard. Calls the API from
  the browser, so the API must stay publicly reachable.

`index.html` has the API URL hardcoded; it must be updated and Pages
redeployed if the API moves.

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

Every job goes through a `run_*.sh` wrapper that does
`set -a; source ~/kite/.env; set +a` and then calls
`venv/bin/python`. **Bare `python3` is the system interpreter and lacks
the dependencies** — a manual run must use the wrapper or the venv.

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
  Dec 2026) and in Telegram history before that.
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
- **Executor port 5001 is firewalled shut** after a credential exposure,
  and now listens on 127.0.0.1 only. It never needs exposing: the API
  moves onto the VPS and calls it over loopback. Rotate
  `EXECUTOR_SECRET` and `KITE_API_SECRET` first — both were exposed.
- **Railway is being retired.** The `/data` volume holds live positions,
  closed-trade history and the candidates archive; that migration needs a
  careful cutover. The runbook and VPS files are in `deploy/vps/`
  (`README.md`). The API will be public through **Tailscale Funnel** on
  local port 8081; cron scripts use 8080, which is never locked out.
- **The dashboard PIN is `UPLOAD_TOKEN`** and, once the API is on the
  VPS, it guards real order placement. Ten wrong guesses lock the public
  port for 15 min; keep it long anyway.
- **Track record is 8 closed positions, −₹2,546** — all predating the
  ATR-target change, and far too few to judge. `backtest.py` replays
  published recommendations against real bars.
- **No position sizing.** Quantity is typed by hand, while stops now
  range 3–10%, so risk per trade varies by 3×.
