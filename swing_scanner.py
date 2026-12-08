"""
Swing Scanner — India NSE
==========================
Daily scan of Nifty 500 for swing trade candidates.
Runs after market close (8:00 PM IST weekdays).

Hard gates (fail any one → skipped, regardless of score):
  - Stock above its OWN 50-DMA, 20-DMA rising (no bear-rally bounces)
  - Not >10% above 20-DMA (overextended setups mean-revert first)
  - Scan-day gain ≤7% (a news spike entered next morning = chasing)
  - Price ≥ ₹50, liquidity ADV ≥3L shares / ₹5Cr ADTV
  - Structural stop within 6% (a wider stop means the setup isn't tight
    — skip the trade, never tighten the stop to force it)
  - Earnings blackout: reports within 14 calendar days → skipped
  - Market regime: Nifty below its 50-DMA → composite floor raised by
    BEARISH_SCORE_BUMP points and candidate list halved

Entry signals — continuous composite score 0–100 (replaces the old "N of 7"
count-vote; magnitude matters now, not just pass/fail). Each signal's old
binary threshold maps to ~50 strength, so a stock that barely cleared a
gate scores around 50 on it, and one deep in the zone scores near 100:
  1. RSI(14)           — 45–75 momentum-zone plateau, ramps either side,
                         then tilted by direction: a rising RSI keeps full
                         strength, one rolling over (falling in-zone) is
                         scaled down — level alone no longer suffices
  2. MACD(12,26,9)     — histogram magnitude (bps of price) + crossover recency
  3. Bollinger Bands   — %B position above the middle band (continuation,
                         not lower-band "bounces" — those were knife-catches)
  4. Volume Surge      — surge-ratio strength, gated to UP-DAYS only
                         (direction-blind volume let distribution days score)
  5. Momentum Breakout — proximity to 52w high / size of 20d resistance break
  6. FII/DII Flow      — net 3-day flow MAGNITUDE (market-wide, not
                         stock-specific) — supersedes the old day-count
                         vote, where 1 of 3 days positive was nearly a
                         free signal point regardless of size
  7. Sector Sentiment  — negative → HARD EXCLUDE (overrides all technicals);
                         else mapped to a 0–100 strength (positive=100,
                         mild_positive=75, neutral=50, cautious=25)

  Weighted sum → composite score (0–100):
    momentum 0.20, volume 0.20, macd 0.15, sentiment 0.15,
    rsi 0.10, bollinger 0.10, fii 0.10
  Candidate if composite ≥ MIN_COMPOSITE_SCORE (62, bullish regime;
  +BEARISH_SCORE_BUMP when Nifty < 50-DMA). These floors translate from
  the old 5/7 (71%) and 6/7 (86%) count gates but are NOT yet backtested
  at this granularity — watch real scan output and recalibrate.

Entry discipline:
  - limit_price = scan close +2%. If it opens above that, the R/R you
    scanned no longer exists — skip, don't chase.

Exit rules (applied by swing_alerter.py):
  - Stop-loss: wider of (buy − 2.0× ATR-14) and 0.5% below the 5-day
    swing low — i.e. below structure, outside one normal day's noise
  - Target 1:  +7%  (book 50%)
  - Target 2:  +12% (book remaining 50%)
  - Min R/R:   1.5 on the blended exit (50% T1 + 50% T2 = +9.5%)
  - Time exit: force exit after 10 trading days
  - Sector cap: max 3 candidates from one sector

Schedule: 0 14 * * 1-5   (8:00 PM IST = 14:00 UTC on weekdays)

Usage:
  python swing_scanner.py           # run scan
  python swing_scanner.py --status  # show today's candidates
  python swing_scanner.py --test    # scan without saving
  python swing_scanner.py --ticker RELIANCE.NS  # scan single stock
"""

import yfinance as yf

# Sent with every API POST; uploads are rejected when the server has
# UPLOAD_TOKEN set and this env var is missing or wrong.
import os as _os_tok
_UPLOAD_AUTH = {"X-Upload-Token": _os_tok.environ["UPLOAD_TOKEN"]} if _os_tok.getenv("UPLOAD_TOKEN") else {}

import pandas as pd
import numpy as np
import csv
import json
import os
import time
import argparse
import urllib.request as _urllib
from urllib.parse import quote as _urlquote
import urllib.error as _urlerr
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

from nse_universe import fetch_nifty500, fetch_swing_universe, NSE_SECTOR_MAP

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────

IST             = ZoneInfo("Asia/Kolkata")
DATA_DIR        = os.getenv("DATA_DIR", "/data")
API_URL         = os.getenv("API_URL", "https://web-production-50eee.up.railway.app").rstrip("/")
CANDIDATES_FILE = os.path.join(DATA_DIR, "swing_candidates.json")
# Every stock that cleared the hard gates on a night, scored or not —
# the comparison group for the published top 10 (see save_pool()).
POOL_DIR        = os.path.join(DATA_DIR, "swing_pool")

# Oracle VPS — used for Zerodha OHLCV (more accurate NSE data than yfinance)
VPS_URL    = os.getenv("ORACLE_VPS_URL", "")
VPS_SECRET = os.getenv("EXECUTOR_SECRET", "")

# Signal parameters
RSI_PERIOD       = 14
RSI_MIN          = 45      # confirmed upswing — not still declining from oversold
RSI_MAX          = 75      # strong breakouts often run 70-75; don't exclude them
# RSI direction tilt — a level in the 45-75 zone is necessary but not
# sufficient. A rising RSI confirms momentum; an RSI rolling over (falling
# even while still in-zone) is losing momentum and gets its strength scaled
# down. Direction is measured as the change over RSI_SLOPE_LOOKBACK bars.
RSI_SLOPE_LOOKBACK = 3     # bars back used to measure RSI direction
RSI_SLOPE_DEADBAND = 1.0   # |Δ| within this = "flat" — no penalty (noise guard)
RSI_SLOPE_FULL_DROP = 6.0  # Δ ≤ −this = full falling penalty (ramped in between)
RSI_FALLING_FACTOR = 0.6   # strength multiplier when RSI is clearly falling
MACD_FAST        = 12
MACD_SLOW        = 26
MACD_SIGNAL      = 9
MACD_CROSS_DAYS  = 5       # crossover within last 5 days
BB_PERIOD        = 20
BB_STD           = 2.0
VOL_SURGE_MULT   = 2.0     # real conviction — volume > 2× 20-day avg ON AN UP-DAY
BREAKOUT_PCT     = 0.08    # within 8% of 52-week high or broke 20d resistance
FII_LOOKBACK     = 3       # days of FII data to check
FII_MIN_POSITIVE = 2       # legacy threshold, kept for the "note" text only —
                           # the composite score uses net flow magnitude instead
FII_SCALE_CR     = 5000.0  # ₹Cr of 3-day net flow treated as "large" for the
                           # strength curve — a rough starting calibration,
                           # not backtested against real flow distributions

MAX_CANDIDATES   = 10      # max candidates to report

# ── Continuous scoring (replaces the old "N of 7 signals" count-vote) ──
# Each signal contributes a 0-100 "strength" (magnitude-aware, not just
# pass/fail), weighted and summed into one composite 0-100 score. See the
# module docstring for the rationale and how each strength curve is anchored.
SIGNAL_WEIGHTS = {
    "momentum":  0.20,   # near 52w high / broke resistance — strongest trend confirmation
    "volume":    0.20,   # surge ON AN UP-DAY — conviction confirmation
    "macd":      0.15,   # trend momentum
    "sentiment": 0.15,   # sector news — contextual, not technical, but matters
    "rsi":       0.10,   # momentum zone — overlaps info with MACD, lower weight
    "bollinger": 0.10,   # overlaps info with MACD/momentum, lower weight
    "fii":       0.10,   # market-wide flow — macro tailwind, not stock-specific
}
assert abs(sum(SIGNAL_WEIGHTS.values()) - 1.0) < 1e-9

MIN_COMPOSITE_SCORE = 62.0   # bullish-regime floor, 0-100 scale
BEARISH_SCORE_BUMP  = 10.0   # added to the floor when Nifty < its 50-DMA
# Translated from the old 5/7 (71%) and 6/7 (86%) count thresholds — not
# yet backtested at this granularity. Watch real scan output and adjust.

# ── Hard gates (not scored — fail any one and the stock is skipped) ──
TREND_DMA            = 50    # stock must close above its own 50-DMA
EXT_MAX_ABOVE_20DMA  = 0.10  # skip if >10% above 20-DMA — overextended, mean-reverts
MAX_DAY_GAIN         = 0.07  # skip if scan-day gain >7% — news spike, you'd be chasing
MIN_PRICE            = 50.0  # skip penny-ish stocks — wide spreads, wild gaps
MAX_STOP_PCT         = 10.0  # outer sanity limit only. Setup quality is judged by
                             # R/R (below), which now means something because the
                             # targets scale with the same ATR the stop does. At 6%
                             # this gate reduced to "ATR must be under 3% of price"
                             # and rejected the highest-scoring setups for being
                             # volatile rather than for being bad.
MAX_CHASE_PCT        = 0.02  # don't enter more than 2% above scan close (gap guard)

# Swing-specific ATR stop
# 2.0× keeps the stop outside one normal day's range after a volume-surge
# day; 1.5× sat inside routine retracement and was the main stop-out driver.
SWING_ATR_MULT   = 2.0
SWING_ATR_PERIOD = 14
SWING_TRAIL_MULT = 1.0     # tighter trail for swing

# Profit targets — scaled to the stock's own volatility.
#
# Fixed percentage targets against an ATR-derived stop made the R/R gate a
# volatility filter rather than a quality filter: risk grew with ATR while
# reward stayed pinned at 7/12%, so R/R collapsed as volatility rose and
# every stock with ATR above ~3% of price was rejected — which is exactly
# the population the momentum and volume-surge signals score highest. It
# was wrong at the calm end too: a 1.5%-ATR stock was asked to travel 8
# ATRs to T2 inside a 10-day hold, so those setups passed and then timed
# out.
#
# In ATR multiples both ends behave. Over a 10-day hold one sigma is about
# sqrt(10) ≈ 3.2 ATR, so T1 at 2.5 ATR is a ~0.8-sigma move and T2 at
# 5 ATR is ~1.6 sigma — ambitious for the second leg, which is why only
# half the position rides to it.
SWING_TARGET_1_ATR = 2.5   # book 50% here
SWING_TARGET_2_ATR = 5.0   # book the remaining 50% here

# Rails, as a percentage of entry. Without them a very quiet stock gets
# targets inside transaction costs, and a very wild one gets targets no
# 10-day hold will reach.
SWING_T1_MIN_PCT = 4.0
SWING_T1_MAX_PCT = 12.0
SWING_T2_MIN_PCT = 7.0
SWING_T2_MAX_PCT = 25.0

# Used only when ATR is unavailable and the stop falls back to a flat 5%.
SWING_TARGET_1   = 0.07
SWING_TARGET_2   = 0.12
SWING_MAX_DAYS   = 10     # force exit after 10 trading days

# Liquidity — swing needs more liquidity than long-term
SWING_MIN_ADV    = 300_000   # 3 lakh shares/day minimum
SWING_MIN_ADTV   = 5.0       # ₹5 crore/day minimum

# ── Microcap slice: tighter gates ─────────────────────────────
# The universe now includes Nifty Microcap 250. Those names commonly sit
# in 5%/10% circuit bands, where a stop-loss GTT can trigger and still
# not fill because the stock is locked with no buyers — protection that
# exists only on paper. Demanding real depth and a higher price is what
# keeps the stop meaningful, so the microcap slice must clear roughly
# double the liquidity and twice the price floor of the core universe.
MICRO_MIN_ADV    = 500_000   # 5 lakh shares/day
MICRO_MIN_ADTV   = 10.0      # ₹10 crore/day
MICRO_MIN_PRICE  = 100.0     # avoid the thin, wide-spread tail

# ── Sector → Bucket mapping (from nse_universe.py) ───────────
# ── Sector → Bucket mapping ───────────────────────────────────
# Uses exact NSE sector names from Nifty 500 classification.
# ELECTRONICS_SEMI is carved out from Capital Goods & Consumer Durables.
# All other stocks map directly to their NSE sector name.

# ── Sector → Bucket mapping ───────────────────────────────────
# Uses exact 20 NSE sector names from Nifty 500 (your Excel file).
# Each stock maps to its NSE sector for sentiment lookup.

NSE_SECTOR_BUCKET = {
    "Financial Services":             "Financial Services",
    "Information Technology":         "Information Technology",
    "Oil Gas And Consumable Fuels":   "Oil Gas And Consumable Fuels",
    "Fast Moving Consumer Goods":     "Fast Moving Consumer Goods",
    "Healthcare":                     "Healthcare",
    "Automobile and Auto Components": "Automobile and Auto Components",
    "Capital Goods":                  "Capital Goods",
    "Metals And Mining":              "Metals And Mining",
    "Consumer Durables":              "Consumer Durables",
    "Chemicals":                      "Chemicals",
    "Construction Materials":         "Construction Materials",
    "Power":                          "Power",
    "Telecommunication":              "Telecommunication",
    "Consumer Services":              "Consumer Services",
    "Services And Logistics":         "Services And Logistics",
    "Realty":                         "Realty",
    "Diversified And Infrastructure": "Diversified And Infrastructure",
    "Textiles And Apparel":           "Textiles And Apparel",
    "Media And Entertainment":        "Media And Entertainment",
    "Paper And Forest Products":      "Paper And Forest Products",
}

# ── Sentiment scoring ─────────────────────────────────────────
# negative  → HARD EXCLUDE (overrides all technical signals)
# cautious  → −1 from signal score
# neutral   → no effect
# mild_positive → +0.5 signal
# positive  → +1 full signal pass
SENTIMENT_SCORE = {
    "negative":      -99,   # sentinel for hard exclude
    "cautious":      -1,
    "neutral":        0,
    "mild_positive":  0.5,
    "positive":       1,
}

# 0-100 strength for the composite score. negative never reaches scoring
# (hard-excluded before the composite is computed) — mapped here only so
# the lookup never KeyErrors on an unexpected label.
SENTIMENT_STRENGTH = {
    "negative":       0.0,
    "cautious":      25.0,
    "neutral":       50.0,
    "mild_positive": 75.0,
    "positive":     100.0,
}


# ─────────────────────────────────────────────
# DATA FETCHER — one call per stock
# ─────────────────────────────────────────────

# Circuit breaker: if Zerodha/Kite is misconfigured (expired token, no
# historical-data subscription, etc.) it fails for EVERY symbol. Rather than
# hit the VPS 500 times and spam two log lines each, give up on Kite after a
# short streak of failures and use yfinance for the rest of the run. Module
# globals reset every run (the scanner is a fresh subprocess each time).
_KITE_DISABLED       = False
_KITE_FAIL_STREAK    = 0
_KITE_FAIL_THRESHOLD = 8
_KITE_LAST_ERR       = ""


def fetch_ohlcv(ticker: str) -> Optional[pd.DataFrame]:
    """
    Fetch ~1 year of daily OHLCV for signal calculation.
    Tries Zerodha via Oracle VPS first (authoritative NSE feed),
    falls back to yfinance if VPS is unreachable or returns no data.
    """
    global _KITE_DISABLED, _KITE_FAIL_STREAK
    symbol = ticker.replace(".NS", "").replace(".BO", "")
    if VPS_URL and not _KITE_DISABLED:
        df = _fetch_ohlcv_kite(symbol)
        if df is not None:
            _KITE_FAIL_STREAK = 0
            return df
        _KITE_FAIL_STREAK += 1
        if _KITE_FAIL_STREAK >= _KITE_FAIL_THRESHOLD:
            _KITE_DISABLED = True
            print(f"  ⛔ Zerodha unavailable after {_KITE_FAIL_STREAK} consecutive "
                  f"failures — {_KITE_LAST_ERR or 'unknown error'}. "
                  f"Switching to yfinance for the rest of this scan.")
        else:
            print(f"  ↩  {symbol}: Zerodha fetch failed — falling back to yfinance")
    return _fetch_ohlcv_yf(ticker)


def _fetch_ohlcv_kite(symbol: str) -> Optional[pd.DataFrame]:
    """Fetch OHLCV from Zerodha via Oracle VPS. Returns DataFrame matching yfinance format."""
    global _KITE_LAST_ERR
    try:
        req = _urllib.Request(
            f"{VPS_URL}/get-historical?symbol={_urlquote(symbol, safe='')}&days=400",
            headers={"X-Executor-Secret": VPS_SECRET},
        )
        with _urllib.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        # The executor echoes back the symbol it actually resolved. If that
        # is not the one we asked for, the response describes a DIFFERENT
        # company — silently scoring it as this one is how a truncated
        # symbol turns into a real-money trade on the wrong stock.
        got = str(data.get("symbol", "")).upper()
        if got and got != symbol.upper():
            _KITE_LAST_ERR = f"asked for {symbol}, got {got}"
            print(f"  ⚠️  Kite OHLCV symbol mismatch: {_KITE_LAST_ERR}")
            return None
        rows = data.get("rows", [])
        if len(rows) < 60:
            return None
        df = pd.DataFrame(rows)
        df["Date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
        df = df.set_index("Date").rename(columns={
            "open": "Open", "high": "High",
            "low":  "Low",  "close": "Close", "volume": "Volume",
        })
        return df[["Open", "High", "Low", "Close", "Volume"]]
    except _urlerr.HTTPError as e:
        # The VPS puts the real Kite error in the JSON body; without reading it
        # we'd only ever see a useless "HTTP Error 400: BAD REQUEST".
        try:
            body = e.read().decode("utf-8", "replace")
            msg  = json.loads(body).get("error", body[:200])
        except Exception:
            msg = str(e)
        _KITE_LAST_ERR = f"HTTP {e.code}: {msg}"
        print(f"  ⚠️  Kite OHLCV error for {symbol}: {_KITE_LAST_ERR}")
        return None
    except Exception as e:
        _KITE_LAST_ERR = str(e)
        print(f"  ⚠️  Kite OHLCV error for {symbol}: {e}")
        return None


def _fetch_ohlcv_yf(ticker: str) -> Optional[pd.DataFrame]:
    """Fetch OHLCV from yfinance (fallback)."""
    try:
        hist = yf.Ticker(ticker).history(period="1y")
        if hist.empty or len(hist) < 60:
            return None
        return hist
    except Exception:
        return None


# ─────────────────────────────────────────────
# CONTINUOUS STRENGTH HELPERS
# ─────────────────────────────────────────────

def _ramp(x: float, lo: float, hi: float) -> float:
    """Linear 0→100 as x goes lo→hi. Clamped outside [lo, hi]."""
    if hi == lo:
        return 100.0 if x >= hi else 0.0
    return float(np.clip((x - lo) / (hi - lo) * 100, 0, 100))


def _trapezoid(x: float, a: float, b: float, c: float, d: float) -> float:
    """0 below a, ramps to 100 at b, flat 100 between b and c, ramps to 0 at d."""
    if x <= a or x >= d:
        return 0.0
    if x < b:
        return _ramp(x, a, b)
    if x <= c:
        return 100.0
    return 100.0 - _ramp(x, c, d)


# ─────────────────────────────────────────────
# SIGNAL CALCULATORS
# ─────────────────────────────────────────────

def _rsi_series(closes: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """RSI series with Wilder's smoothing — matches TradingView/Kite chart
    values. (A plain rolling mean gives noticeably different readings near
    the gates.)"""
    delta  = closes.diff().dropna()
    gain   = delta.clip(lower=0)
    loss   = (-delta).clip(lower=0)
    avg_g  = gain.ewm(alpha=1/period, min_periods=period, adjust=False).mean()
    avg_l  = loss.ewm(alpha=1/period, min_periods=period, adjust=False).mean()
    rs     = avg_g / avg_l.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def calc_rsi(closes: pd.Series, period: int = RSI_PERIOD) -> float:
    """Latest RSI value (Wilder's smoothing)."""
    rsi = _rsi_series(closes, period).dropna()
    return round(float(rsi.iloc[-1]), 2) if not rsi.empty else 50.0


def calc_rsi_strength(rsi: float, slope: float = 0.0) -> float:
    """0-100 strength. The 45-75 zone is the full-strength plateau; partial
    credit ramps in/out over a 15-point band on each side instead of a hard
    cliff. Direction tilt: a rising/flat RSI keeps full credit, while an RSI
    rolling over (falling while still in-zone — losing momentum) is scaled
    down toward RSI_FALLING_FACTOR. The penalty ramps from the deadband to a
    full drop so there's no cliff between "flat" and "falling"."""
    base = _trapezoid(rsi, RSI_MIN - 15, RSI_MIN, RSI_MAX, RSI_MAX + 15)
    if slope < -RSI_SLOPE_DEADBAND:
        drop   = min(1.0, (-slope - RSI_SLOPE_DEADBAND) /
                          (RSI_SLOPE_FULL_DROP - RSI_SLOPE_DEADBAND))
        base  *= 1.0 - drop * (1.0 - RSI_FALLING_FACTOR)
    return round(base, 1)


def calc_macd(closes: pd.Series) -> dict:
    """
    MACD(12,26,9). Returns MACD line, signal line, histogram, whether a
    bullish crossover happened in last MACD_CROSS_DAYS days, and a
    continuous 0-100 strength for the composite score.
    """
    ema12  = closes.ewm(span=MACD_FAST,  adjust=False).mean()
    ema26  = closes.ewm(span=MACD_SLOW,  adjust=False).mean()
    macd   = ema12 - ema26
    signal = macd.ewm(span=MACD_SIGNAL, adjust=False).mean()
    hist   = macd - signal

    # Bullish crossover = MACD crossed ABOVE signal in last N days
    crossed, cross_days_ago = False, None
    for i in range(1, min(MACD_CROSS_DAYS + 1, len(hist))):
        if hist.iloc[-i] > 0 and hist.iloc[-(i+1)] <= 0:
            crossed, cross_days_ago = True, i
            break

    hist_growing = float(hist.iloc[-1]) > float(hist.iloc[-2]) if len(hist) >= 2 else False
    macd_above   = float(macd.iloc[-1]) > float(signal.iloc[-1])

    # Strength: histogram magnitude in basis points of price (comparable
    # across stocks regardless of absolute share price), boosted by a
    # fresh crossover — a cross is the strongest form of this signal even
    # before the histogram has had time to build magnitude.
    curr_price = float(closes.iloc[-1])
    hist_bps   = (float(hist.iloc[-1]) / curr_price) * 10000 if curr_price else 0.0
    strength   = _ramp(hist_bps, -10, 50)
    if crossed:
        strength = max(strength, 100.0 - (cross_days_ago - 1) * (100.0 / MACD_CROSS_DAYS))
    elif macd_above and hist_growing:
        strength = max(strength, 50.0)

    return {
        "macd":          round(float(macd.iloc[-1]), 4),
        "signal":        round(float(signal.iloc[-1]), 4),
        "histogram":     round(float(hist.iloc[-1]), 4),
        "bullish_cross": crossed,
        "cross_days_ago":cross_days_ago,
        "macd_above":    macd_above,
        "hist_growing":  hist_growing,
        "strength":      round(strength, 1),
    }


def calc_bollinger(hist: pd.DataFrame) -> dict:
    """
    Bollinger Bands(20, 2σ).
    Signal: price crossed middle band from below in last 2 days.
    """
    closes = hist["Close"]
    sma    = closes.rolling(BB_PERIOD).mean()
    std    = closes.rolling(BB_PERIOD).std()
    upper  = sma + BB_STD * std
    lower  = sma - BB_STD * std

    curr   = float(closes.iloc[-1])
    mid    = float(sma.iloc[-1])
    prev   = float(closes.iloc[-2])
    prev_m = float(sma.iloc[-2])

    # Crossed middle from below: prev < prev_mid AND curr > curr_mid
    crossed_mid = prev < prev_m and curr > mid
    # near_lower kept for info only — buying a lower-band touch is a
    # mean-reversion entry, and pairing it with a momentum-style ATR stop
    # produced knife-catches that drove the stop-out rate. Not a signal.
    near_lower  = float(closes.iloc[-2]) <= float(lower.iloc[-2]) * 1.01

    pct_b = round((curr - float(lower.iloc[-1])) /
                  (float(upper.iloc[-1]) - float(lower.iloc[-1]) + 1e-9) * 100, 1)

    # Strength: plateau just above the middle band (confirmed continuation),
    # ramping back down near the upper band (extended, mean-reversion risk).
    strength = _trapezoid(pct_b, 30, 50, 80, 100)
    if crossed_mid:
        strength = max(strength, 50.0)

    return {
        "upper":        round(float(upper.iloc[-1]), 2),
        "middle":       round(mid, 2),
        "lower":        round(float(lower.iloc[-1]), 2),
        "current":      round(curr, 2),
        "crossed_mid":  crossed_mid,
        "near_lower":   near_lower,
        "signal":       crossed_mid,
        "pct_b":        pct_b,
        "strength":     round(strength, 1),
    }


def calc_volume_surge(hist: pd.DataFrame) -> dict:
    """Volume surge: today > 2× 20-day average — on an UP-day.

    Volume alone is direction-blind: a stock dumping 8% on 3× volume is
    distribution, not accumulation, yet it used to score this point and
    then get bought as a 'bounce'. Surge now requires close > prev close
    AND close > open (buyers finished in control of the day)."""
    vol       = hist["Volume"]
    closes    = hist["Close"]
    opens     = hist["Open"]
    avg_20    = float(vol.iloc[-21:-1].mean())
    today_vol = float(vol.iloc[-1])
    ratio     = round(today_vol / avg_20, 2) if avg_20 > 0 else 1.0
    up_day    = (float(closes.iloc[-1]) > float(closes.iloc[-2])
                 and float(closes.iloc[-1]) > float(opens.iloc[-1]))
    surge     = ratio >= VOL_SURGE_MULT and up_day

    # Strength: zero on a down/flat day regardless of volume — this is the
    # exact distribution-day case the up_day requirement exists to exclude,
    # so the continuous score must not partially reward it either.
    strength = _ramp(ratio, 0.5, 3.5) if up_day else 0.0
    if surge:
        strength = max(strength, 50.0)

    return {
        "today_vol":  int(today_vol),
        "avg_20d":    int(avg_20),
        "ratio":      ratio,
        "up_day":     up_day,
        "surge":      surge,
        "strength":   round(strength, 1),
    }


def calc_momentum_breakout(hist: pd.DataFrame) -> dict:
    """Price within 3% of 52-week high OR breaking above 20-day resistance."""
    closes    = hist["Close"]
    highs     = hist["High"]
    high_52w  = float(highs.iloc[-252:].max()) if len(highs) >= 252 else float(highs.max())
    curr      = float(closes.iloc[-1])
    pct_from  = round((high_52w - curr) / high_52w * 100, 2)

    # 20-day resistance break: curr > max(high) of last 20 days (excluding today)
    res_20d   = float(highs.iloc[-21:-1].max())
    broke_20d = curr > res_20d
    signal    = pct_from <= BREAKOUT_PCT * 100 or broke_20d

    # Strength: take the stronger of the two paths (OR logic preserved).
    # near_52w_strength: 100 at the high itself, 0 at 2x the old 8% gate.
    # breakout_strength: how far above (or below) the 20d resistance, in %.
    near_52w_strength = max(0.0, 100.0 * (1 - pct_from / (BREAKOUT_PCT * 100 * 2)))
    breakout_pct      = (curr - res_20d) / res_20d * 100 if res_20d else 0.0
    breakout_strength = _ramp(breakout_pct, -4, 4)
    strength          = max(near_52w_strength, breakout_strength)
    if signal:
        strength = max(strength, 50.0)

    return {
        "high_52w":     round(high_52w, 2),
        "current":      round(curr, 2),
        "pct_from_52w": pct_from,
        "near_52w":     pct_from <= BREAKOUT_PCT * 100,
        "broke_20d_res":broke_20d,
        "res_20d":      round(res_20d, 2),
        "signal":       signal,
        "strength":     round(strength, 1),
    }


def check_hard_gates(hist: pd.DataFrame) -> Optional[str]:
    """
    Hard disqualifiers, checked before any scoring. Returns a reason
    string if the stock fails, else None.

    These are not scored signals — a breakout setup in a downtrending
    stock, or one already 12% above its 20-DMA, fails at a far higher
    rate regardless of how many momentum boxes it ticks.
    """
    closes = hist["Close"]
    curr   = float(closes.iloc[-1])
    prev   = float(closes.iloc[-2])

    # Penny / illiquid price floor
    if curr < MIN_PRICE:
        return f"price ₹{curr:.0f} < ₹{MIN_PRICE:.0f} floor"

    # Stock's own trend: must close above its 50-DMA, and the 20-DMA
    # must be rising (vs 5 sessions ago). Bear-rally bounces fail here.
    if len(closes) >= TREND_DMA:
        dma50 = float(closes.rolling(TREND_DMA).mean().iloc[-1])
        if curr < dma50:
            return f"below own 50-DMA (₹{curr:,.1f} < ₹{dma50:,.1f}) — downtrend"
    dma20_series = closes.rolling(20).mean()
    if len(dma20_series.dropna()) >= 6:
        if float(dma20_series.iloc[-1]) <= float(dma20_series.iloc[-6]):
            return "20-DMA falling — no established short-term uptrend"

    # Overextension: >10% above 20-DMA mean-reverts before it continues
    dma20 = float(dma20_series.iloc[-1]) if not np.isnan(dma20_series.iloc[-1]) else None
    if dma20 and curr > dma20 * (1 + EXT_MAX_ABOVE_20DMA):
        return (f"{(curr/dma20-1)*100:.1f}% above 20-DMA "
                f"(max {EXT_MAX_ABOVE_20DMA*100:.0f}%) — overextended")

    # News-spike day: entering tomorrow means chasing today's +7%+ pop
    day_gain = (curr - prev) / prev if prev > 0 else 0
    if day_gain > MAX_DAY_GAIN:
        return (f"scan-day spike +{day_gain*100:.1f}% "
                f"(max +{MAX_DAY_GAIN*100:.0f}%) — would be chasing")

    return None


def calc_fii_signal(fii_data: list) -> dict:
    """
    Market-wide FII/DII net flow (same value applied to every ticker that
    day — this is a macro tailwind/headwind, not a stock-specific signal).
    fii_data: list of {date, fii_net_cr, dii_net_cr} sorted newest first.

    Strength is driven by NET FLOW MAGNITUDE over the last FII_LOOKBACK
    days, not the day-count vote the old binary signal used — "2 of 3
    days positive" was nearly always true regardless of size (a free
    signal point), so magnitude is a more honest read of how strong the
    institutional tailwind actually is.

    When the collector feed is down, fii_data is empty. The old "no data"
    return was missing the net_3d_cr key that analyse_stock() reads
    unconditionally — every ticker raised a KeyError here, was caught by
    the scan loop's generic except, and was silently skipped. So a broken
    FII feed didn't just make this one signal harder to pass; it crashed
    every stock before scoring and produced zero candidates outright.
    Treat "no data" as neutral pass-through (strength 50, same as missing
    sector sentiment) instead of a penalty, and log loudly so a real
    outage is still visible in Railway logs.
    """
    if not fii_data or len(fii_data) < 1:
        return {"signal": True, "net_3d_cr": 0.0, "positive_days": 0, "total_days": 0,
                "data_available": False, "strength": 50.0,
                "note": "⚠️ No FII data available — excluded from scoring (neutral)"}

    recent   = fii_data[:FII_LOOKBACK]
    pos      = sum(1 for r in recent if r.get("fii_net_cr", 0) > 0)
    net_3d   = sum(r.get("fii_net_cr", 0) for r in recent)
    strength = float(np.clip(50 + 50 * (net_3d / FII_SCALE_CR), 0, 100))

    return {
        "signal":        pos >= FII_MIN_POSITIVE,
        "positive_days": pos,
        "total_days":    len(recent),
        "net_3d_cr":     round(net_3d, 2),
        "strength":      round(strength, 1),
        "note":          f"FII net ₹{net_3d:.0f}Cr over {len(recent)}d ({pos}/{len(recent)} days positive)",
    }


def _nifty_closes():
    """Nifty 50 daily closes from Zerodha, or None to fall back to yfinance.

    The regime sets the score floor and candidate cap for the ENTIRE scan,
    so it should come from the same feed as the stock data it gates —
    but it must never be able to abort the run, hence the quiet None.
    Kite lists indices in the NSE instrument dump under a spaced trading
    symbol; try the known spellings rather than assume one."""
    if not VPS_URL:
        return None
    for sym in ("NIFTY 50", "NIFTY50"):
        try:
            req = _urllib.Request(
                f"{VPS_URL}/get-historical?symbol={_urlquote(sym)}&days=200",
                headers={"X-Executor-Secret": VPS_SECRET},
            )
            with _urllib.urlopen(req, timeout=15) as r:
                rows = json.loads(r.read().decode()).get("rows", [])
            if len(rows) >= 50:
                s = pd.Series([float(x["close"]) for x in rows])
                return s
        except Exception:
            continue
    print("  ↩  Nifty index not available from Zerodha — using yfinance for regime")
    return None


def fetch_market_regime() -> dict:
    """
    Nifty 50 vs its 50-DMA. Breakout/momentum entries have a much lower
    hit rate when the index is below trend, so the scan raises the signal
    bar and cuts the candidate count instead of buying every bounce in a
    falling market.
    """
    closes, source = _nifty_closes(), "zerodha"
    if closes is None:
        source = "yfinance"
    try:
        if closes is None:
            hist = yf.Ticker("^NSEI").history(period="6mo")
            if hist.empty or len(hist) < 50:
                raise ValueError("insufficient index history")
            closes = hist["Close"]
        if len(closes) < 50:
            raise ValueError("insufficient index history")
        close = float(closes.iloc[-1])
        dma50 = float(closes.rolling(50).mean().iloc[-1])
        print(f"  📐 Regime source: {source}")
        return {
            "nifty_close": round(close, 1),
            "dma_50":      round(dma50, 1),
            "bullish":     close > dma50,
            "source":      source,
        }
    except Exception as e:
        return {"nifty_close": None, "dma_50": None, "bullish": True,
                "note": f"regime check failed ({e}) — defaulting to bullish"}


EARNINGS_BLACKOUT_DAYS = 14   # calendar days — covers the 10-trading-day max hold

def earnings_within_blackout(ticker: str) -> Optional[str]:
    """
    Return the earnings date string if the stock reports within the blackout
    window, else None. A swing entry that holds through results is a coin
    flip, not a setup. Only called for stocks that already passed signals,
    so the extra API call is cheap.
    """
    try:
        cal = yf.Ticker(ticker).calendar
        dates = []
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                dates = list(ed)
            elif ed is not None:
                dates = [ed]
        elif cal is not None and hasattr(cal, "loc"):   # old DataFrame API
            if "Earnings Date" in getattr(cal, "index", []):
                dates = [d for d in cal.loc["Earnings Date"] if d is not None]
        for d in dates:
            if hasattr(d, "date") and not isinstance(d, date):
                d = d.date()
            if isinstance(d, date):
                delta = (d - date.today()).days
                if 0 <= delta <= EARNINGS_BLACKOUT_DAYS:
                    return str(d)
    except Exception:
        pass
    return None


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _tgt_pct(c: dict, which: int) -> float:
    """The percentage move to a candidate's target.

    Derived from the candidate's own prices when the stored field is
    missing — never from a constant, and never defaulted to zero. A
    target printed as "+0.0%" next to a real rupee level looks like a
    number rather than like missing data, which is the worst way for
    this to fail.
    """
    v = c.get(f"target{which}_pct")
    if v is not None:
        return float(v)
    tgt  = c.get(f"target{which}") or 0
    base = c.get("current_price") or c.get("buy_price") or c.get("price") or 0
    return ((tgt / base - 1) * 100) if (tgt and base) else 0.0


def calc_atr(hist: pd.DataFrame, period: int = SWING_ATR_PERIOD) -> Optional[float]:
    """ATR calculation — same as screener.py."""
    try:
        sub = hist.tail(period + 1).copy()
        if len(sub) < period + 1:
            return None
        sub["prev_close"] = sub["Close"].shift(1)
        sub["tr1"] = sub["High"] - sub["Low"]
        sub["tr2"] = (sub["High"] - sub["prev_close"]).abs()
        sub["tr3"] = (sub["Low"]  - sub["prev_close"]).abs()
        sub["tr"]  = sub[["tr1","tr2","tr3"]].max(axis=1)
        return round(float(sub["tr"].iloc[1:].mean()), 2)
    except Exception:
        return None


# ─────────────────────────────────────────────
# LIQUIDITY CHECK
# ─────────────────────────────────────────────

def passes_liquidity(hist: pd.DataFrame, ticker: str,
                     slice_name: str = "core") -> tuple[bool, str]:
    """Swing trading needs higher liquidity than long-term investing —
    and the microcap slice needs materially more than the core universe
    (see MICRO_MIN_* for why: a stop is worthless in a locked circuit)."""
    micro  = slice_name == "micro"
    min_adv  = MICRO_MIN_ADV  if micro else SWING_MIN_ADV
    min_adtv = MICRO_MIN_ADTV if micro else SWING_MIN_ADTV
    vol    = hist["Volume"]
    closes = hist["Close"]
    adv    = float(vol.iloc[-30:].mean())
    curr   = float(closes.iloc[-1])
    adtv   = round(adv * curr / 1e7, 2)  # in ₹ crore

    if micro and curr < MICRO_MIN_PRICE:
        return False, f"microcap ₹{curr:.0f} < ₹{MICRO_MIN_PRICE:.0f} floor"
    if adv < min_adv:
        return False, f"ADV {adv/1e5:.1f}L < min {min_adv/1e5:.1f}L shares/day"
    if adtv < min_adtv:
        return False, f"ADTV ₹{adtv:.1f}Cr < min ₹{min_adtv}Cr/day"
    return True, ""


# ─────────────────────────────────────────────
# STOP-LOSS + TARGETS
# ─────────────────────────────────────────────

def compute_swing_levels(hist: pd.DataFrame, buy_price: float) -> dict:
    """Compute stop-loss and profit targets for a swing trade.

    Stop placement (the old version was the main loss driver):
      - OLD: buy − 1.5×ATR from the surge-day close. After a high-volume
        breakout day, a routine 1-2 ATR retracement walked straight
        through it. Plus the R/R≥1.5-to-T1 filter mathematically capped
        the stop at 4.67%, so the scanner *selected for* stops inside
        daily noise.
      - NEW: the WIDER (lower) of 2.0×ATR and the 5-day swing low —
        i.e. below actual structure, where the breakout is genuinely
        invalidated. If that level is >MAX_STOP_PCT away the setup
        isn't tight enough and the trade is skipped (in analyse_stock),
        instead of artificially tightening the stop.

    Targets are ATR multiples too (see SWING_TARGET_1_ATR), clamped to
    the rails. Because both sides of the ratio scale with the same ATR,
    R/R no longer degrades as volatility rises: it lands near 1.9 for
    any stock whose stop is the 2×ATR leg. When the 5-day swing low sits
    materially below that, R/R drops — and that is the signal the gate
    should act on, since it means structure, not volatility, is forcing
    a wide stop.

    R/R uses the blended exit (50% at T1, 50% at T2), not T1 alone, so a
    structurally-correct stop isn't filtered out for being honest about
    risk.
    """
    atr = calc_atr(hist)
    if atr and atr > 0:
        atr_stop    = buy_price - SWING_ATR_MULT * atr
        struct_stop = float(hist["Low"].iloc[-5:].min()) * 0.995  # under 5-day swing low
        stop  = round(min(atr_stop, struct_stop), 2)
        trail = round(SWING_TRAIL_MULT * atr, 2)
        src   = "ATR+STRUCT"
    else:
        stop  = round(buy_price * 0.95, 2)   # 5% fallback
        trail = round(buy_price * 0.02, 2)
        atr   = None
        src   = "FALLBACK"

    stop_pct   = round((buy_price - stop) / buy_price * 100, 2)

    # Targets in ATR multiples, clamped to the rails, so the reward scales
    # with the same volatility the stop does. Without ATR there is nothing
    # to scale to, so the flat fallback percentages apply.
    if atr:
        t1_pct = _clamp(SWING_TARGET_1_ATR * atr / buy_price * 100,
                        SWING_T1_MIN_PCT, SWING_T1_MAX_PCT)
        t2_pct = _clamp(SWING_TARGET_2_ATR * atr / buy_price * 100,
                        SWING_T2_MIN_PCT, SWING_T2_MAX_PCT)
        # The rails are independent, so a stock clamped at one end could
        # otherwise come out with T2 at or below T1.
        t2_pct = max(t2_pct, t1_pct + 2.0)
    else:
        t1_pct = SWING_TARGET_1 * 100
        t2_pct = SWING_TARGET_2 * 100

    target1    = round(buy_price * (1 + t1_pct / 100), 2)
    target2    = round(buy_price * (1 + t2_pct / 100), 2)
    # Blended reward: half booked at T1, half at T2
    blended_reward = buy_price * (0.5 * t1_pct + 0.5 * t2_pct) / 100
    rr_ratio   = round(blended_reward / (buy_price - stop), 2) if stop < buy_price else 0

    return {
        "atr":          atr,
        "atr_mult":     SWING_ATR_MULT,
        "stop_loss":    stop,
        "stop_pct":     stop_pct,
        "trailing":     trail,
        "target1":      target1,
        "target2":      target2,
        "target1_pct":  round(t1_pct, 2),   # varies per stock now — the
        "target2_pct":  round(t2_pct, 2),   # display layers must not assume 7/12
        "rr_ratio":     rr_ratio,  # blended reward / risk
        "max_days":     SWING_MAX_DAYS,
        "source":       src,
    }


# ─────────────────────────────────────────────
# SINGLE STOCK ANALYSER
# ─────────────────────────────────────────────

# ── Why a scan found nothing ─────────────────────────────────────
# A zero-candidate night is ambiguous on its own: the market may
# genuinely have no setups, the score floor may be out of reach, or a
# gate may be silently rejecting everything. These record WHERE stocks
# dropped out and how close the best ones came, so the answer is in the
# log instead of needing a code read.
_REJECTS: dict = {}
_NEAR_MISSES: list = []
# One row per stock that cleared liquidity, the hard gates and the
# sentiment exclusion — whatever its score. Saved nightly so backtest.py
# can ask whether the top 10 beat everything else that was eligible.
_POOL: list = []

# Gate messages carry the value that failed — "price ₹30 < ₹50 floor",
# "12.1% above 20-DMA". Counting the raw string makes one bucket per
# price and per percentage, so the tally fragments into singletons and
# genuine categories drop out of the top of the summary. Collapsing the
# values keeps "50-DMA" and "20-DMA" distinct, which carry meaning,
# while merging the amounts, which do not.
_GATE_VALUE = __import__("re").compile(
    r"₹\s?[\d,]*\.?\d+|[-+]?[\d,]*\.?\d+\s?%")


def _reason_key(text: str) -> str:
    head = text.split("(")[0].split("—")[0].strip()
    merged = _GATE_VALUE.sub(
        lambda m: "₹N" if "₹" in m.group(0) else "N%", head)
    return merged[:48]


def _reject(reason: str):
    _REJECTS[reason] = _REJECTS.get(reason, 0) + 1


def _reset_scan_diagnostics():
    _REJECTS.clear()
    _NEAR_MISSES.clear()
    _POOL.clear()


def analyse_stock(ticker: str, fii_data: list, sentiment_signals: dict,
                  min_composite: float = MIN_COMPOSITE_SCORE,
                  nse_sector: str = None, slice_name: str = "core") -> Optional[dict]:
    """
    Run all signals on a single stock.
    Returns candidate dict if the weighted composite score (0-100) ≥
    min_composite, else None. min_composite is raised by BEARISH_SCORE_BUMP
    when the market regime is bearish.
    """
    hist = fetch_ohlcv(ticker)
    if hist is None:
        _reject("no price data")
        return None

    # Liquidity gate first
    liquid, liq_reason = passes_liquidity(hist, ticker, slice_name)
    if not liquid:
        _reject("liquidity")
        return None

    # Hard gates: own-trend, overextension, news-spike, price floor.
    # Checked before scoring — a high technical score doesn't rescue
    # a setup that fails any of these.
    gate_fail = check_hard_gates(hist)
    if gate_fail:
        # The gate text starts with the rule that failed — keep just that
        # so the tally shows WHICH gate is doing the filtering.
        _reject("gate: " + _reason_key(gate_fail))
        return None

    closes = hist["Close"]
    curr   = float(closes.iloc[-1])

    # ── Calculate all 6 technical signals ─────────────────────
    # RSI with direction: the level must be in-zone (45-75) AND we measure
    # whether it's rising or rolling over, so strength reflects momentum
    # direction, not just where the value sits.
    rsi_ser      = _rsi_series(closes).dropna()
    rsi          = round(float(rsi_ser.iloc[-1]), 2) if not rsi_ser.empty else 50.0
    rsi_prev     = (float(rsi_ser.iloc[-1 - RSI_SLOPE_LOOKBACK])
                    if len(rsi_ser) > RSI_SLOPE_LOOKBACK else rsi)
    rsi_slope    = round(rsi - rsi_prev, 2)
    rsi_strength = calc_rsi_strength(rsi, rsi_slope)
    rsi_dir      = ("rising"  if rsi_slope >  RSI_SLOPE_DEADBAND else
                    "falling" if rsi_slope < -RSI_SLOPE_DEADBAND else "flat")
    macd    = calc_macd(closes)
    bb      = calc_bollinger(hist)
    vol     = calc_volume_surge(hist)
    mom     = calc_momentum_breakout(hist)
    fii     = calc_fii_signal(fii_data)

    # ── Score each signal — "pass" kept for the existing pass/fail
    # display (dashboard's "signals passed/failed" breakdown); "strength"
    # (0-100) and "weight" feed the composite score below. ─────────────
    signals = {
        "rsi": {
            "pass":     RSI_MIN <= rsi <= RSI_MAX,
            "value":    rsi,
            "strength": rsi_strength,
            "weight":   SIGNAL_WEIGHTS["rsi"],
            "note":     (
                f"RSI {rsi:.1f} {rsi_dir} "
                + ("✅ momentum zone" if RSI_MIN <= rsi <= RSI_MAX
                   else f"❌ outside {RSI_MIN}-{RSI_MAX}")
                + (" ⚠️ rolling over — momentum fading" if rsi_dir == "falling"
                   and RSI_MIN <= rsi <= RSI_MAX else "")
            ),
        },
        "macd": {
            "pass":     macd["bullish_cross"] or (macd["macd_above"] and macd["hist_growing"]),
            "value":    macd["histogram"],
            "strength": macd["strength"],
            "weight":   SIGNAL_WEIGHTS["macd"],
            "note":     f"MACD {'✅ bullish cross' if macd['bullish_cross'] else ('✅ above+growing' if macd['macd_above'] and macd['hist_growing'] else '❌ no momentum')}",
        },
        "bollinger": {
            "pass":     bb["signal"],
            "value":    bb["pct_b"],
            "strength": bb["strength"],
            "weight":   SIGNAL_WEIGHTS["bollinger"],
            "note":     f"BB %B={bb['pct_b']:.0f}% {'✅ crossed middle' if bb['crossed_mid'] else ('✅ near lower' if bb['near_lower'] else '❌')}",
        },
        "volume": {
            "pass":     vol["surge"],
            "value":    vol["ratio"],
            "strength": vol["strength"],
            "weight":   SIGNAL_WEIGHTS["volume"],
            "note":     f"Volume {vol['ratio']:.1f}× avg {'✅ surge' if vol['surge'] else '❌ normal'}",
        },
        "momentum": {
            "pass":     mom["signal"],
            "value":    mom["pct_from_52w"],
            "strength": mom["strength"],
            "weight":   SIGNAL_WEIGHTS["momentum"],
            "note":     f"{'✅ near 52w high' if mom['near_52w'] else ('✅ broke 20d resistance' if mom['broke_20d_res'] else '❌')} ({mom['pct_from_52w']:.1f}% from 52w)",
        },
        "fii": {
            "pass":     fii["signal"],
            "value":    fii["net_3d_cr"],
            "strength": fii["strength"],
            "weight":   SIGNAL_WEIGHTS["fii"],
            "note":     fii["note"],
        },
    }

    # ── Legacy count (informational only — composite score below is
    # what actually gates and ranks candidates now) ───────────────────
    tech_score = sum(1 for s in signals.values() if s["pass"])

    # ── Signal 7: Sector Sentiment ────────────────────────────
    # Fetch stock info once — reused for sentiment + name below
    try:
        info       = yf.Ticker(ticker).info
        name       = info.get("longName", ticker.replace(".NS",""))
        sector_raw = info.get("sector","") or info.get("industry","") or ""
    except Exception:
        info       = {}
        name       = ticker.replace(".NS","")
        sector_raw = ""

    # Determine the NSE sector bucket for the sentiment lookup.
    # Prefer the authoritative NSE classification passed in from the Nifty
    # 500 universe (industry → NSE_SECTOR_MAP) — its names match the sentiment
    # signal keys exactly. yfinance reports GICS-style sectors ("Consumer
    # Cyclical", "Technology", …) that rarely match the NSE bucket names,
    # which is what left stocks like MARUTI showing "unmapped → neutral".
    bucket_key = nse_sector if nse_sector in NSE_SECTOR_BUCKET else None
    if not bucket_key:
        # Fallback (single-ticker debug runs, or a sector we couldn't map):
        # best-effort substring match against yfinance's sector string.
        sector_lower = sector_raw.lower()
        for nse_sec in NSE_SECTOR_BUCKET:
            if nse_sec.lower() in sector_lower or sector_lower in nse_sec.lower():
                bucket_key = nse_sec
                break
    if bucket_key:
        sector_raw = bucket_key   # report the NSE sector (consistent across app)

    sentiment_val         = "neutral"
    sentiment_score_adj   = 0.0
    excluded_by_sentiment = False

    if bucket_key and sentiment_signals:
        sentiment_val = sentiment_signals.get(bucket_key, "neutral")
        adj = SENTIMENT_SCORE.get(sentiment_val, 0)
        if adj == -99:
            excluded_by_sentiment = True   # HARD EXCLUDE
        else:
            sentiment_score_adj = float(adj)

    sent_emoji = (
        "🚫" if excluded_by_sentiment else
        "✅" if sentiment_score_adj > 0 else
        "⚠️" if sentiment_score_adj < 0 else "➖"
    )
    sentiment_strength = SENTIMENT_STRENGTH.get(sentiment_val, 50.0)
    signals["sentiment"] = {
        "pass":     sentiment_score_adj > 0,
        "value":    sentiment_val,
        "strength": sentiment_strength,
        "weight":   SIGNAL_WEIGHTS["sentiment"],
        "note":     (
            f"{sent_emoji} {bucket_key or 'unmapped'} → {sentiment_val}"
            + (" (HARD EXCLUDE)" if excluded_by_sentiment else
               f" ({sentiment_score_adj:+.1f})" if sentiment_score_adj != 0 else "")
        ),
    }

    # Hard exclude — negative sentiment disqualifies regardless of technicals
    if excluded_by_sentiment:
        _reject("negative sector sentiment")
        print(f"  🚫 {ticker} EXCLUDED — negative sentiment ({bucket_key})")
        return None

    # ── Composite score: weighted sum of all 7 strengths (0-100) ──────
    # Replaces the old "tech_score (0-6) + sentiment modifier" count-vote.
    score = sum(sig["strength"] * sig["weight"] for sig in signals.values())
    for sig in signals.values():
        sig["contribution"] = round(sig["strength"] * sig["weight"], 1)

    # Every eligible stock goes in the pool with the levels it would have
    # been given, so the published picks can be compared with the rest.
    # The earnings check runs for all of them: Oct-Nov is results season,
    # and a pool full of earnings gambles would make the picks look good
    # for the wrong reason. Never lets the pool break the scan.
    pool_row = None
    try:
        lv = compute_swing_levels(hist, curr)
        pool_row = {
            "ticker":      ticker,
            "score":       round(score, 1),
            "scan_price":  round(curr, 2),
            "limit_price": round(curr * (1 + MAX_CHASE_PCT), 2),
            "stop_loss":   lv["stop_loss"],
            "target1":     lv["target1"],
            "target2":     lv["target2"],
            "stop_pct":    lv["stop_pct"],
            "rr_ratio":    lv["rr_ratio"],
            "sector":      sector_raw,
            "universe":    slice_name,
            "earnings":    earnings_within_blackout(ticker) or "",
            "stage":       "passed",
            # The parts of the score, and how stretched the stock already
            # was, so a later backtest can ask which ones predict returns.
            **{f"sig_{k}": round(float(v.get("strength", 0)), 1)
               for k, v in signals.items()},
            "rsi":             rsi,
            "vol_ratio":       vol["ratio"],
            "pct_above_20dma": (round((curr / bb["middle"] - 1) * 100, 2)
                                if bb.get("middle") else ""),
            "ret_5d":          (round((curr / float(closes.iloc[-6]) - 1) * 100, 2)
                                if len(closes) > 5 else ""),
        }
        _POOL.append(pool_row)
    except Exception as e:
        print(f"  ⚠️  {ticker}: pool record skipped ({e})")

    def _stage(name):
        if pool_row is not None:
            pool_row["stage"] = name

    if score < min_composite:
        _reject(f"score below floor ({min_composite:.0f})")
        _NEAR_MISSES.append((round(score, 1), ticker))
        _stage("below_floor")
        return None

    # Earnings blackout — don't hold a 10-day swing through quarterly results
    earnings_date = (pool_row["earnings"] if pool_row is not None
                     else earnings_within_blackout(ticker))
    if earnings_date:
        _reject("earnings blackout")
        _stage("earnings")
        print(f"  📅 {ticker} skipped — earnings {earnings_date} inside "
              f"{EARNINGS_BLACKOUT_DAYS}-day blackout window")
        return None

    # ── Swing levels ──────────────────────────────────────────
    levels = compute_swing_levels(hist, curr)

    # Structural stop too far away → setup isn't tight, skip the trade
    # (do NOT tighten the stop to force the trade — that was the old failure mode)
    if levels["stop_pct"] > MAX_STOP_PCT:
        _reject(f"stop wider than {MAX_STOP_PCT:.0f}%")
        _NEAR_MISSES.append((round(score, 1), ticker + " (stop too wide)"))
        _stage("stop_too_wide")
        return None

    # Filter poor R/R — blended reward must be 1.5× the structural risk
    if levels["rr_ratio"] < 1.5:
        _reject("R/R below 1.5")
        _NEAR_MISSES.append((round(score, 1), ticker + " (R/R too low)"))
        _stage("low_rr")
        return None

    # ── Conviction (based on the composite 0-100 score) ─────────
    conviction = "HIGH" if score >= 80 else "MEDIUM" if score >= 65 else "LOW"

    # ── Optimal entry calculation ──────────────────────────────
    # The scan close is the signal confirmation price, not the entry price.
    # Entry should be placed at the technical level the signal is anchored to:
    #
    # Breakout trade (volume surge + broke 20d resistance):
    #   The breakout happened FROM the 20d resistance. A pullback to that
    #   level is the ideal entry — you're buying confirmed support, not the spike.
    #
    # BB-cross trade (price crossed 20-DMA from below):
    #   The 20-DMA is the anchor. Enter just above it (0.3% buffer for slippage).
    #
    # Pure momentum (RSI/MACD only, no structural breakout):
    #   No strong structural level nearby; use a small pullback from close.
    #
    # In all cases: optimal_entry is capped at the scan close (never above).
    bb_mid  = bb["middle"]                    # 20-DMA = Bollinger middle band
    r20d    = mom.get("res_20d", curr)        # 20-day resistance level
    vol_fired = signals["volume"]["pass"]
    mom_fired = signals["momentum"]["pass"]
    bb_fired  = signals["bollinger"]["pass"]

    if vol_fired and mom_fired:
        # Breakout: ideal entry is the broken resistance (now support)
        raw_entry = max(bb_mid, r20d * 1.001)
    elif bb_fired:
        # BB-cross: anchor is the 20-DMA just crossed
        raw_entry = bb_mid * 1.003
    else:
        # RSI/MACD momentum: small pullback from close
        raw_entry = curr * 0.985

    optimal_entry = round(min(raw_entry, curr), 2)

    # Entry type label for the UI
    if vol_fired and mom_fired:
        entry_type = "breakout-pullback"
        entry_basis = f"broken 20d resistance ₹{r20d:.2f}"
    elif bb_fired:
        entry_type = "bb-cross"
        entry_basis = f"20-DMA ₹{bb_mid:.2f}"
    else:
        entry_type = "momentum-dip"
        entry_basis = "1.5% pullback from scan close"

    return {
        "ticker":        ticker,
        "name":          name,
        "sector":        sector_raw,
        "universe":      slice_name,
        "scanned_at":    datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "current_price": round(curr, 2),
        "score":         round(score, 1),
        "tech_score":    tech_score,   # legacy 0-6 count, informational only
        "max_score":     100,
        "conviction":    conviction,
        # Signals detail
        "signals":       signals,
        # Sentiment
        "sentiment_val":    sentiment_val,
        "sentiment_bucket": bucket_key or "unmapped",
        # Technical values
        "rsi":           rsi,
        "rsi_slope":     rsi_slope,
        "macd_hist":     macd["histogram"],
        "bb_pct_b":      bb["pct_b"],
        "bb_middle":     round(bb_mid, 2),
        "vol_ratio":     vol["ratio"],
        "pct_from_52w":  mom["pct_from_52w"],
        "res_20d":       round(r20d, 2),
        "fii_net_3d":    fii["net_3d_cr"],
        # Entry levels
        "optimal_entry": optimal_entry,
        "entry_type":    entry_type,
        "entry_basis":   entry_basis,
        # Absolute maximum chase price (R/R breaks above this)
        "limit_price":   round(curr * (1 + MAX_CHASE_PCT), 2),
        "entry_note":    f"Optimal entry ₹{optimal_entry:.2f} ({entry_basis}). Hard limit ₹{curr * (1 + MAX_CHASE_PCT):.2f}.",
        # Swing levels
        "stop_loss":     levels["stop_loss"],
        "stop_pct":      levels["stop_pct"],
        "trailing_stop": levels["trailing"],
        "target1":       levels["target1"],
        "target2":       levels["target2"],
        # Carried through explicitly — every display layer reads these
        # rather than a constant, because targets vary per stock.
        "target1_pct":   levels["target1_pct"],
        "target2_pct":   levels["target2_pct"],
        "rr_ratio":      levels["rr_ratio"],
        "max_days":      SWING_MAX_DAYS,
        "atr":           levels["atr"],
        "atr_source":    levels["source"],
        # Liquidity
        "adv":           int(hist["Volume"].iloc[-30:].mean()),
        "adtv_cr":       round(float(hist["Volume"].iloc[-30:].mean()) * curr / 1e7, 2),
    }


# ─────────────────────────────────────────────
# FII DATA FETCHER
# ─────────────────────────────────────────────


SENTIMENT_MAX_AGE_DAYS = 1   # the sentiment job runs daily at 17:00 UTC, 30 min before the scan


def _sentiment_age_days(data: dict) -> Optional[int]:
    """Days since a sentiment file was produced, or None if it carries no date."""
    raw = str((data or {}).get("scan_date") or (data or {}).get("generated_at") or "")[:10]
    try:
        made = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None
    # generated_at is an IST date and can be a day ahead of the UTC date.
    return max(0, (date.today() - made).days)


def _flatten_signals(sector_signals: dict) -> dict:
    out = {}
    for sector, val in (sector_signals or {}).items():
        if isinstance(val, dict):
            out[sector] = val.get("signal", "neutral")
        elif isinstance(val, str):
            out[sector] = val
    return out


def fetch_sentiment_signals(alert: bool = True) -> dict:
    """
    Fetch per-sector swing sentiment signals.
    Priority:
      1. swing_news_sentiment.json (from swing_news_sentiment.py) — direct file read
      2. /signals API endpoint — fallback if file not available
    Returns {sector_name: signal_string} e.g. {"Healthcare": "positive", ...}

    Only signals at most SENTIMENT_MAX_AGE_DAYS old are used. The file read
    used to have no date check, so when the 17:00 sentiment job failed the
    scan silently scored on whatever file was left behind, however old.
    Stale or missing sentiment now scores every sector neutral (strength
    50, no hard exclude) and, when alert is set, says so on Telegram.
    """
    stale = []   # "where (age)" for each source that had signals but was too old

    def _accept(where: str, data: dict, signals: dict) -> bool:
        if not signals:
            return False
        age = _sentiment_age_days(data)
        if age is None or age > SENTIMENT_MAX_AGE_DAYS:
            stale.append(f"{where} ({'undated' if age is None else f'{age} days old'})")
            print(f"  ⚠️  Sentiment from {where} is "
                  f"{'undated' if age is None else f'{age} days old'} — not used")
            return False
        return True

    # ── Priority 1: local file ────────────────────────────────
    local_file = os.path.join(DATA_DIR, "swing_news_sentiment.json")
    if os.path.exists(local_file):
        try:
            with open(local_file) as f:
                data = json.load(f)
            signals = _flatten_signals(data.get("signals", {}))
            if _accept("local file", data, signals):
                print(f"  ✅ Sentiment loaded from file ({len(signals)} sectors)")
                return signals
        except Exception as e:
            print(f"  ⚠️  Could not read swing sentiment file: {e}")

    # ── Priority 2: API /signals endpoint ────────────────────
    try:
        req = _urllib.Request(
            f"{API_URL}/signals",
            headers={"Accept": "application/json"}
        )
        with _urllib.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())

        # swing_news_sentiment is stored as {signals: {sector: {signal, score, ...}}}
        swing_raw = data.get("swing_news_sentiment", {})
        if swing_raw:
            # Handle both direct and payload-wrapped formats
            inner = swing_raw.get("payload", swing_raw)
            signals = _flatten_signals(inner.get("signals", {}))
            if _accept("API", inner, signals):
                print(f"  ✅ Swing sentiment loaded from API ({len(signals)} sectors)")
                return signals

        # Fallback: long-term news_signals (4 broad buckets — partial coverage)
        news = data.get("news_signals", {})
        if isinstance(news, dict):
            inner = news.get("payload", news)
            signals = _flatten_signals(inner.get("signals", {}))
            if _accept("long-term news signals", inner, signals):
                print(f"  ⚠️  Swing sentiment not found — using long-term signals "
                      f"({len(signals)} buckets, partial coverage)")
                return signals
    except Exception as e:
        print(f"  ⚠️  Could not fetch sentiment signals: {e}")

    why = ("only stale sentiment found: " + "; ".join(stale)) if stale \
        else "no sentiment signals found"
    print(f"  ⚠️  {why} — every sector scored neutral")
    if alert:
        _scanner_tg(
            "⚠️ <b>Swing scan: sector sentiment not fresh</b>\n"
            f"{why}.\n"
            "Tonight every sector is scored neutral and no sector is excluded. "
            "Check that swing_news_sentiment.py ran at 17:00 UTC "
            "(logs/swing_news_sentiment.log on the VPS)."
        )
    return {}


def fetch_fii_data() -> list:
    """Fetch FII/DII data from API. Returns list sorted newest first."""
    url = f"{API_URL}/fiidii"
    try:
        req = _urllib.Request(url, headers={"Accept": "application/json"})
        with _urllib.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        if isinstance(data, list):
            print(f"  ✅ FII data loaded from {url}: {len(data)} days")
            return sorted(data, key=lambda x: x.get("date",""), reverse=True)
        return []
    except Exception as e:
        print(f"  ⚠️  Could not fetch FII data from {url} ({e}) — "
              f"FII signal will fail for every stock today")
        return []


# ─────────────────────────────────────────────
# MAIN SCANNER
# ─────────────────────────────────────────────

def _acquire_scan_lock() -> bool:
    """Claim the shared scan lock via the API. The cron runs on the Oracle
    VPS while the dashboard's manual trigger runs on Railway — two different
    machines, so a local lock file can't see across them. The API (always
    on Railway) is the one place both sides can reach."""
    try:
        req = _urllib.Request(
            f"{API_URL}/swing/scan/claim",
            data=b"{}",
            headers={"Content-Type": "application/json", **_UPLOAD_AUTH},
            method="POST",
        )
        with _urllib.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode()).get("ok", True)
    except _urlerr.HTTPError as e:
        if e.code == 409:
            return False
        print(f"  ⚠️  Scan-lock API error ({e}) — proceeding without lock.")
        return True
    except Exception as e:
        print(f"  ⚠️  Could not reach scan-lock API ({e}) — proceeding without lock.")
        return True


def _release_scan_lock():
    try:
        req = _urllib.Request(
            f"{API_URL}/swing/scan/release",
            data=b"{}",
            headers={"Content-Type": "application/json", **_UPLOAD_AUTH},
            method="POST",
        )
        _urllib.urlopen(req, timeout=10).close()
    except Exception as e:
        print(f"  ⚠️  Could not release scan lock via API ({e})")


def run_scan(test_mode: bool = False, single_ticker: str = None) -> list:
    """Lock-guarded entry point — protects the cron and the manual dashboard
    trigger from stepping on each other. Single-ticker/test runs are exempt
    since they don't save and are used for quick manual debugging."""
    guard = not test_mode and not single_ticker
    if guard and not _acquire_scan_lock():
        print("⏭  Scan already in progress (lock held) — skipping this run.")
        return []
    try:
        return _run_scan_impl(test_mode=test_mode, single_ticker=single_ticker)
    finally:
        if guard:
            _release_scan_lock()


def _run_scan_impl(test_mode: bool = False, single_ticker: str = None) -> list:
    """
    Scan Nifty 500 for swing trade candidates.
    Returns sorted list of candidates (best score first).
    """
    # ── Step 0: Market regime — tighten the bar in a falling market ──
    regime = fetch_market_regime()
    if regime["bullish"]:
        min_composite  = MIN_COMPOSITE_SCORE
        max_candidates = MAX_CANDIDATES
        regime_label   = "🟢 BULLISH (Nifty above 50-DMA)"
    else:
        min_composite  = MIN_COMPOSITE_SCORE + BEARISH_SCORE_BUMP
        max_candidates = max(MAX_CANDIDATES // 2, 3)
        regime_label   = "🔴 BEARISH (Nifty below 50-DMA) — bar raised"

    print(f"\n{'='*58}")
    print(f"  📈 SWING SCANNER — INDIA NSE")
    print(f"  {datetime.now(IST).strftime('%d %B %Y, %I:%M %p IST')}")
    print(f"  Regime: {regime_label}")
    if regime.get("nifty_close"):
        print(f"  Nifty: {regime['nifty_close']:,.1f}  |  50-DMA: {regime['dma_50']:,.1f}")
    print(f"  Min composite score: {min_composite:.0f}/100  |  Max candidates: {max_candidates}")
    print(f"  Holding: 1-2 weeks  |  Targets: {SWING_TARGET_1_ATR:.1f}×ATR / {SWING_TARGET_2_ATR:.1f}×ATR (per stock)")
    print(f"{'='*58}\n")

    # ── Step 1: Get universe ──────────────────────────────────
    # sector_map: ticker → authoritative NSE sector bucket (industry →
    # NSE_SECTOR_MAP). Passed into analyse_stock so the sentiment lookup
    # uses the real NSE sector instead of guessing from yfinance's GICS
    # labels (which left most stocks "unmapped → neutral").
    sector_map, slice_map = {}, {}
    if single_ticker:
        tickers = [single_ticker if single_ticker.endswith(".NS")
                   else single_ticker + ".NS"]
        print(f"  Single ticker mode: {tickers[0]}")
    else:
        print("  Fetching swing universe (Total Market 750 + Microcap 250)...")
        uni_df   = fetch_swing_universe()
        tickers  = uni_df["nse_ticker"].tolist() if not uni_df.empty else []
        if not uni_df.empty:
            sector_map = {
                row["nse_ticker"]: NSE_SECTOR_MAP.get(row["industry"])
                for _, row in uni_df.iterrows()
            }
            slice_map = {
                row["nse_ticker"]: row.get("slice", "core")
                for _, row in uni_df.iterrows()
            }
        n_micro = sum(1 for s in slice_map.values() if s == "micro")
        print(f"  Universe: {len(tickers)} stocks "
              f"({len(tickers) - n_micro} core + {n_micro} microcap)")
        # Zerodha's history API is ~3 req/sec, so a wider net costs real
        # wall-clock time. Say so up front rather than letting the 11 PM
        # cron look hung.
        est_min = len(tickers) * (0.4 if VPS_URL else 0.3) / 60
        print(f"  Estimated scan time: ~{est_min:.0f} min "
              f"(rate-limited fetches, not a hang)")

    # ── Step 2: Fetch FII data once ───────────────────────────
    print("  Fetching FII/DII data...")
    fii_data = fetch_fii_data()
    print(f"  FII data: {len(fii_data)} days available")

    # ── Step 3: Fetch sentiment signals once ──────────────────
    print("  Fetching sentiment signals...")
    sentiment_signals = fetch_sentiment_signals(alert=not (test_mode or single_ticker))
    if sentiment_signals:
        for bkt, sent in sentiment_signals.items():
            excl = " ← 🚫 HARD EXCLUDE for this bucket's stocks" if sent == "negative" else ""
            print(f"    {bkt}: {sent}{excl}")

    # ── Step 3: Scan each stock ───────────────────────────────
    _reset_scan_diagnostics()
    candidates  = []
    scanned     = 0
    liq_fail    = 0
    sig_fail    = 0

    ohlcv_src = f"Zerodha ({VPS_URL})" if VPS_URL else "yfinance (fallback)"
    print(f"\n  OHLCV source: {ohlcv_src}")
    print(f"  Scanning {len(tickers)} stocks...\n")

    for ticker in tickers:
        try:
            result = analyse_stock(ticker, fii_data, sentiment_signals,
                                   min_composite, sector_map.get(ticker),
                                   slice_map.get(ticker, "core"))
            scanned += 1

            if result is None:
                sig_fail += 1
            else:
                candidates.append(result)
                conv = result["conviction"]
                emoji = "🔥" if conv == "HIGH" else "⚡" if conv == "MEDIUM" else "✳️"
                sent_icon = {"positive":"🟢","mild_positive":"🟡","neutral":"⬜","cautious":"🟠","negative":"🔴"}.get(result.get("sentiment_val","neutral"),"⬜")
                micro_tag = " µ" if result.get("universe") == "micro" else ""
                print(f"  {emoji} {ticker:<20}{micro_tag} Score:{result['score']:.1f}/100  "
                      f"RSI:{result['rsi']:.0f}  "
                      f"Vol:{result['vol_ratio']:.1f}×  "
                      f"Sent:{sent_icon}{result.get('sentiment_val','—')[:4]}  "
                      f"{conv}")

            if scanned % 50 == 0:
                print(f"  ... {scanned}/{len(tickers)} scanned, "
                      f"{len(candidates)} candidates so far")

            # Zerodha historical data limit: 3 req/sec → sleep ≥ 0.35s
            time.sleep(0.4 if VPS_URL else 0.3)

        except Exception as e:
            print(f"  ⚠️  {ticker}: {e}")
            continue

    # ── Step 4: Sort and filter (max 3 per sector so one hot sector
    #            can't fill the whole list) ─────────────────────
    candidates.sort(key=lambda x: (x["score"], x["rr_ratio"]), reverse=True)
    MAX_PER_SECTOR = 3
    top, sector_count = [], {}
    for c in candidates:
        sec = c.get("sector") or "Unknown"
        if sector_count.get(sec, 0) >= MAX_PER_SECTOR:
            continue
        top.append(c)
        sector_count[sec] = sector_count.get(sec, 0) + 1
        if len(top) >= max_candidates:
            break

    # ── Step 5: Print report ──────────────────────────────────
    print(f"\n{'='*58}")
    print(f"  SCAN COMPLETE")
    print(f"  Scanned: {scanned} | Candidates: {len(candidates)} | Showing: {len(top)}")
    if _REJECTS:
        ranked = sorted(_REJECTS.items(), key=lambda x: -x[1])
        print(f"  Where they dropped out:")
        for reason, n in ranked[:8]:
            print(f"    {n:>4}  {reason}")
        # Always make the figures add up — a summary that silently omits
        # the tail is how a real category goes unnoticed.
        rest = sum(n for _, n in ranked[8:])
        if rest:
            print(f"    {rest:>4}  other ({len(ranked) - 8} more reasons)")
        print(f"    {'─' * 34}")
        print(f"    {sum(_REJECTS.values()):>4}  rejected of {scanned} scanned")
    if _NEAR_MISSES:
        best = sorted(_NEAR_MISSES, reverse=True)[:5]
        print(f"  Closest misses (needed {min_composite:.0f}):")
        for sc, tk in best:
            print(f"    {sc:>5.1f}  {tk}")
    print(f"{'='*58}")

    for i, c in enumerate(top, 1):
        print(f"\n  {'─'*54}")
        print(f"  {i}. {c['ticker']:<18} [{c['conviction']}]  Score: {c['score']}/100")
        print(f"     {c['name']}")
        print(f"     Price: ₹{c['current_price']:,.2f}  |  "
              f"Vol: {c['vol_ratio']:.1f}× avg  |  "
              f"RSI: {c['rsi']:.0f}")
        print(f"     Stop:  ₹{c['stop_loss']:,.2f}  ({c['stop_pct']:.1f}% below)")
        print(f"     T1:    ₹{c['target1']:,.2f}  (+{_tgt_pct(c, 1):.1f}% — sell 50%)")
        print(f"     T2:    ₹{c['target2']:,.2f}  (+{_tgt_pct(c, 2):.1f}% — sell 50%)")
        print(f"     R/R:   {c['rr_ratio']:.2f}×  |  Max hold: {c['max_days']} days")
        print(f"     Signals (strength × weight = contribution):")
        for sig_name, sig in c["signals"].items():
            print(f"       {'✅' if sig['pass'] else '❌'} {sig_name:<12} "
                  f"{sig.get('strength', 0):.0f} × {sig.get('weight', 0):.2f} "
                  f"= {sig.get('contribution', 0):.1f}   {sig['note']}")

    # ── Step 6: Save and post ─────────────────────────────────
    if not test_mode:
        save_candidates(top, regime)
        # Manual dashboard runs are priced intraday, not at the close the
        # backtest assumes — keep them out of the comparison data.
        if not single_ticker and os.getenv("SWING_SCAN_SOURCE") != "manual":
            save_pool(top, regime)
        send_telegram_alert(top)

        # ── Step 7: Chain the AI red-team so verdicts ALWAYS accompany a
        # fresh scan, instead of waiting for a separate cron (which left a
        # window where candidates showed no AI verdict). Non-fatal: a scan
        # must never fail because the red-team did. Needs ANTHROPIC_API_KEY.
        if os.getenv("ANTHROPIC_API_KEY"):
            try:
                print("\n  🛡  Running AI red-team on the fresh candidates...")
                import ai_redteam
                ai_redteam.main(dry_run=False)
            except Exception as e:
                print(f"  ⚠️  Red-team chaining failed (non-fatal): {e}")
        else:
            print("  ℹ️  ANTHROPIC_API_KEY not set — skipping red-team chaining.")

    return top


# ─────────────────────────────────────────────
# SAVE + POST TO API
# ─────────────────────────────────────────────

def _scanner_tg(html_msg: str):
    """Minimal Telegram sender for scanner-level alerts (e.g. upload failed)."""
    token   = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        body = json.dumps({"chat_id": chat_id, "text": html_msg,
                           "parse_mode": "HTML"}).encode()
        req = _urllib.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=body, headers={"Content-Type": "application/json"}, method="POST")
        _urllib.urlopen(req, timeout=10)
    except Exception as e:
        print(f"  ⚠️  Scanner Telegram failed: {e}")


POOL_FIELDS = ["ticker", "scan_date", "limit_price", "stop_loss", "target1", "target2",
               "score", "scan_price", "stop_pct", "rr_ratio", "sector", "universe",
               "earnings", "stage", "picked", "regime"] + \
              [f"sig_{k}" for k in SIGNAL_WEIGHTS] + \
              ["rsi", "vol_ratio", "pct_above_20dma", "ret_5d"]


def save_pool(top: list, regime: dict = None, scan_date: str = None) -> Optional[str]:
    """Write tonight's eligible pool to POOL_DIR/<scan_date>.csv.

    The columns are the ones backtest.py reads, so a month of these files
    replays as-is: `backtest.py ~/kite/data/swing_pool/*.csv`. picked=1
    marks the stocks that were published. A re-run on the same date
    overwrites, matching "the last run of a date counts" in log_to_recs.
    Never raises: a scan must not fail because this file could not be written.
    """
    try:
        day = scan_date or str(date.today())
        picked = {c["ticker"] for c in top}
        reg = ("bullish" if (regime or {}).get("bullish") else
               "bearish" if regime else "")
        os.makedirs(POOL_DIR, exist_ok=True)
        path = os.path.join(POOL_DIR, f"{day}.csv")
        tmp = path + ".tmp"
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=POOL_FIELDS, extrasaction="ignore")
            w.writeheader()
            for row in _POOL:
                w.writerow({**row, "scan_date": day, "regime": reg,
                            "picked": 1 if row["ticker"] in picked else 0})
        os.replace(tmp, path)
        print(f"  ✅ Eligible pool saved: {path} ({len(_POOL)} stocks, "
              f"{len(picked)} picked)")
        return path
    except Exception as e:
        print(f"  ⚠️  Could not save the eligible pool (non-fatal): {e}")
        return None


def save_candidates(candidates: list, regime: dict = None):
    """Save candidates to disk and POST to API."""
    os.makedirs(DATA_DIR, exist_ok=True)

    output = {
        "generated_at":   datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "scan_date":      str(date.today()),
        "total_candidates": len(candidates),
        "market_regime":  regime or {},
        "candidates":     candidates,
    }

    with open(CANDIDATES_FILE, "w") as f:
        json.dump(output, f, indent=2, default=str)
    print(f"\n  ✅ Candidates saved: {CANDIDATES_FILE}")

    # POST to API — retry a few times, and if it ultimately fails, alert on
    # Telegram. Previously a failed upload only printed to a log nobody
    # watches, so the scan would Telegram fresh candidates while the
    # dashboard silently kept serving the last successful upload.
    upload_url = f"{API_URL}/swing/candidates/upload"
    print(f"  📤 POSTing {len(candidates)} candidates to: {upload_url}")
    if not _UPLOAD_AUTH:
        print("  ⚠️  UPLOAD_TOKEN not set — the API will reject this upload (401).")
    payload = json.dumps(
        {"type": "swing_candidates", "payload": output}, default=str
    ).encode("utf-8")
    last_err = None
    for attempt in range(3):
        try:
            req1 = _urllib.Request(
                upload_url, data=payload,
                headers={"Content-Type": "application/json", **_UPLOAD_AUTH},
                method="POST",
            )
            with _urllib.urlopen(req1, timeout=15) as r:
                print(f"  ✅ Candidates POSTed to API: {r.read().decode()}")
            return
        except _urlerr.HTTPError as e:
            try:
                body = e.read().decode()
            except Exception:
                body = ""
            last_err = f"HTTP {e.code} {body[:120]}"
            # Auth/permission errors won't fix themselves on retry
            if e.code in (401, 403):
                break
        except Exception as e:
            last_err = str(e)
        time.sleep(2 ** attempt)

    print(f"  🚨 Could not POST candidates to {upload_url} ({last_err}) — "
          f"dashboard will NOT see today's scan results")
    _scanner_tg(
        f"🚨 <b>Swing scan upload FAILED</b>\n"
        f"Found {len(candidates)} candidates but could not send them to the "
        f"dashboard ({last_err}).\n"
        f"The dashboard is still showing the previous scan. Fix: check "
        f"UPLOAD_TOKEN / API_URL on the VPS, or tap “Run Scan” on the dashboard."
    )


# ─────────────────────────────────────────────
# TELEGRAM ALERT
# ─────────────────────────────────────────────

def _why_nothing_text() -> str:
    """A short 'why' for the zero-candidate Telegram. Without it that
    message is indistinguishable from a scan that crashed or never ran."""
    if not _REJECTS and not _NEAR_MISSES:
        return ""
    parts = []
    top = sorted(_REJECTS.items(), key=lambda x: -x[1])[:3]
    if top:
        parts.append("\n\n_Where they dropped out:_\n"
                     + "\n".join(f"  {n} — {r}" for r, n in top))
    if _NEAR_MISSES:
        best = sorted(_NEAR_MISSES, reverse=True)[:3]
        parts.append("\n_Closest misses:_\n"
                     + "\n".join(f"  {sc:.1f} — {tk}" for sc, tk in best))
    return "".join(parts)


def send_telegram_alert(candidates: list):
    """Send daily swing scan summary to Telegram."""
    import urllib.request as _ur
    import urllib.error   as _ure

    token   = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")

    if not token or not chat_id:
        print("  ⚠️  Telegram not configured.")
        return

    if not candidates:
        msg = (
            f"📈 *Swing Scanner — {date.today().strftime('%d %b %Y')}*\n\n"
            f"No swing candidates found today.\n"
            f"Market conditions may not be favourable."
            + _why_nothing_text()
        )
    else:
        lines = [f"📈 *Swing Candidates — {date.today().strftime('%d %b %Y')}*\n"]
        lines.append(f"Found *{len(candidates)}* candidates\n")

        for i, c in enumerate(candidates[:5], 1):
            conv_emoji = "🔥" if c["conviction"] == "HIGH" else "⚡" if c["conviction"] == "MEDIUM" else "✳️"
            sigs_passed = [k for k, v in c["signals"].items() if v["pass"]]

            limit = c.get("limit_price")
            lines.append(
                f"{conv_emoji} *{i}. {c['ticker'].replace('.NS','')}* "
                f"[{c['conviction']}] Score: {c['score']:.0f}/100\n"
                f"  Price: ₹{c['current_price']:,.2f}"
                + (f" | Enter ≤ ₹{limit:,.2f} (skip if gaps above)" if limit else "") + "\n"
                f"  Stop:  ₹{c['stop_loss']:,.2f} ({c['stop_pct']:.1f}% below)\n"
                f"  T1: ₹{c['target1']:,.2f} (+{_tgt_pct(c, 1):.1f}%) | "
                f"T2: ₹{c['target2']:,.2f} (+{_tgt_pct(c, 2):.1f}%)\n"
                f"  R/R: {c['rr_ratio']:.2f}× | Signals: {', '.join(sigs_passed)}\n"
            )

        if len(candidates) > 5:
            lines.append(f"_...and {len(candidates)-5} more on dashboard_")

        lines.append(f"\n⏱ Hold up to {SWING_MAX_DAYS} trading days")
        lines.append(f"🛑 Set stop-loss on Kite before entering")
        msg = "\n".join(lines)

    # Flag dashboard-triggered runs so the completion alert is distinguishable
    # from the scheduled cron's alert.
    if os.getenv("SWING_SCAN_SOURCE") == "manual":
        msg = "🔘 *Manual run (dashboard)*\n\n" + msg

    # Trim to Telegram limit
    if len(msg) > 4096:
        msg = msg[:4000] + "\n\n_(truncated)_"

    try:
        payload = json.dumps({
            "chat_id":    chat_id,
            "text":       msg,
            "parse_mode": "Markdown",
        }).encode("utf-8")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        req = _ur.Request(url, data=payload,
                          headers={"Content-Type": "application/json"},
                          method="POST")
        with _ur.urlopen(req, timeout=15) as r:
            r.read()
            print(f"  ✅ Telegram alert sent")
    except Exception as e:
        print(f"  ⚠️  Telegram failed: {e}")


# ─────────────────────────────────────────────
# STATUS
# ─────────────────────────────────────────────

def show_status():
    """Show today's saved candidates."""
    if not os.path.exists(CANDIDATES_FILE):
        print("No swing candidates found. Run: python swing_scanner.py")
        return

    with open(CANDIDATES_FILE) as f:
        data = json.load(f)

    print(f"\n{'='*58}")
    print(f"  SWING CANDIDATES — {data.get('scan_date','')}")
    print(f"  Generated: {data.get('generated_at','')}")
    print(f"  Total: {data.get('total_candidates', 0)}")
    print(f"{'='*58}")

    for c in data.get("candidates", []):
        conv = c["conviction"]
        emoji = "🔥" if conv == "HIGH" else "⚡" if conv == "MEDIUM" else "✳️"
        print(f"\n  {emoji} {c['ticker']:<20} Score:{c['score']}/100  "
              f"RSI:{c['rsi']:.0f}  R/R:{c['rr_ratio']:.2f}×")
        print(f"     ₹{c['current_price']:,.2f}  →  "
              f"Stop:₹{c['stop_loss']:,.2f}  "
              f"T1:₹{c['target1']:,.2f}  "
              f"T2:₹{c['target2']:,.2f}")


# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Swing Scanner — India NSE")
    parser.add_argument("--status", action="store_true", help="Show latest candidates")
    parser.add_argument("--test",   action="store_true", help="Scan without saving")
    parser.add_argument("--ticker", type=str, default=None,
                        help="Scan a single ticker (e.g. RELIANCE or RELIANCE.NS)")
    args = parser.parse_args()

    if args.status:
        show_status()
    else:
        try:
            run_scan(test_mode=args.test, single_ticker=args.ticker)
        except BaseException as e:
            # BaseException so a SIGTERM/MemoryError kill is reported too —
            # those leave no upload AND no alert, so the only symptom is
            # silence for days.
            print(f"🚨 Swing scan crashed: {type(e).__name__}: {e}")
            try:
                _scanner_tg(
                    f"🚨 <b>Swing scan FAILED</b>\n"
                    f"{type(e).__name__}: {e}\n\n"
                    f"No candidates were produced tonight — the dashboard is "
                    f"still showing the previous scan. Check swing_scan.log "
                    f"on the VPS."
                )
            except Exception:
                pass
            raise
