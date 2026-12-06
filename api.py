"""
API Server — Serves portfolio data to the Netlify dashboard
============================================================
Routes:
  GET  /portfolio/latest  → latest portfolio JSON
  POST /portfolio/upload  → screener posts results here
  GET  /fiidii            → FII/DII history
  GET  /signals           → policy + news + llm signals
  GET  /health            → health check
"""

from flask import Flask, jsonify, request
import glob
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from urllib.parse import quote as _urlquote

app = Flask(__name__)


def _q(symbol: str) -> str:
    """URL-encode a trading symbol for use in a query string.

    NSE symbols contain ampersands — M&M, M&MFIN, J&KBANK, ARE&M, GVT&D.
    Interpolated raw, the '&' terminates the parameter and the symbol is
    silently truncated to its first fragment: '?symbol=M&M' is read as
    symbol='M'. The lookup then 404s, or — worse — resolves to whatever
    instrument that fragment happens to name. Every quote, historical and
    exit-price call must go through this.
    """
    return _urlquote(str(symbol or ""), safe="")

# ── Write protection ─────────────────────────────────────────────
# Every /upload endpoint is reachable from the public internet and the
# API URL ships inside the public dashboard HTML. When UPLOAD_TOKEN is
# set, all POST */upload* requests must carry a matching X-Upload-Token
# header. Unset = open (backwards compatible) — but see the startup
# check below: an API that can reach the executor refuses to run open.
UPLOAD_TOKEN = os.getenv("UPLOAD_TOKEN", "")

if os.getenv("ORACLE_VPS_URL") and not UPLOAD_TOKEN:
    # The token is all that stands between the internet and
    # /kite/place-order. Failing open here would let anyone trade.
    raise SystemExit("api.py: UPLOAD_TOKEN is empty but ORACLE_VPS_URL is set — "
                     "refusing to expose order placement without a token.")

# Requests arriving on PUBLIC_PORT came through the tunnel; others came
# from cron scripts on the same machine. Only public requests count
# toward the lockout, so a guessing attacker cannot lock the crons out.
# Unset (Railway): every request is public.
PUBLIC_PORT = os.getenv("PUBLIC_PORT", "")
AUTH_MAX_FAILS = 10            # wrong tokens allowed per window
AUTH_WINDOW_SEC = 15 * 60
AUTH_LOCKOUT_SEC = 15 * 60
_auth_fails: list = []         # timestamps of recent public failures
_auth_locked_until = 0.0
_auth_lock = threading.Lock()

_WRITE_PATH_MARKERS = ("/upload", "/add", "/remove", "/trigger", "/queue")


def _is_public_request() -> bool:
    return not PUBLIC_PORT or str(request.environ.get("SERVER_PORT", "")) == PUBLIC_PORT


def _check_token(supplied: str):
    """None if the token is right, else the error response.

    Public requests are throttled: after AUTH_MAX_FAILS wrong tokens in
    AUTH_WINDOW_SEC, every public token check is refused for
    AUTH_LOCKOUT_SEC — the right token too, or the lockout would not stop
    a guesser. A short dashboard PIN is otherwise guessable in minutes.
    """
    global _auth_locked_until
    public = _is_public_request()
    now = time.time()
    if public:
        with _auth_lock:
            if now < _auth_locked_until:
                wait = int(_auth_locked_until - now)
                return jsonify({"error": f"too many failed attempts — locked for {wait}s"}), 429
    if hmac.compare_digest(supplied.encode(), UPLOAD_TOKEN.encode()):
        return None
    if public:
        alert = False
        with _auth_lock:
            _auth_fails[:] = [t for t in _auth_fails if now - t < AUTH_WINDOW_SEC]
            _auth_fails.append(now)
            if len(_auth_fails) >= AUTH_MAX_FAILS:
                _auth_locked_until = now + AUTH_LOCKOUT_SEC
                _auth_fails.clear()
                alert = True
        if alert:
            threading.Thread(target=_tg, daemon=True, args=(
                f"🔒 API locked for {AUTH_LOCKOUT_SEC // 60} min after {AUTH_MAX_FAILS} "
                f"wrong tokens in {AUTH_WINDOW_SEC // 60} min. If that wasn't you, "
                f"someone is guessing the dashboard PIN — change UPLOAD_TOKEN.",)).start()
    return jsonify({"error": "unauthorized — missing or bad X-Upload-Token"}), 401


@app.before_request
def _enforce_upload_token():
    if request.method != "POST" or not any(m in request.path for m in _WRITE_PATH_MARKERS):
        return None
    if not UPLOAD_TOKEN:
        return None
    return _check_token(request.headers.get("X-Upload-Token", ""))


def _require_upload_token():
    """Same check as _enforce_upload_token() but without the path-marker
    gate — for POST routes that need the token enforced regardless of
    whether their path happens to match _WRITE_PATH_MARKERS."""
    if not UPLOAD_TOKEN:
        return None
    return _check_token(request.headers.get("X-Upload-Token", ""))


# Zerodha postback authenticity. Kite signs every postback with
# checksum = sha256(order_id + order_timestamp + api_secret). Set
# KITE_API_SECRET (same value as the VPS .env) to enforce verification;
# unset = accepted without verification (backwards compatible).
KITE_API_SECRET = os.getenv("KITE_API_SECRET", "")


def _verify_postback_checksum(data: dict) -> bool:
    if not KITE_API_SECRET:
        return True
    expected = hashlib.sha256(
        (str(data.get("order_id", "")) +
         str(data.get("order_timestamp", "")) +
         KITE_API_SECRET).encode()
    ).hexdigest()
    return hmac.compare_digest(str(data.get("checksum", "")), expected)


@app.route("/auth/verify", methods=["POST", "OPTIONS"])
def auth_verify():
    """Dashboard PIN check. With UPLOAD_TOKEN set the PIN lives only in
    the server env; the public HTML no longer needs a hardcoded PIN."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    if not UPLOAD_TOKEN:
        return jsonify({"ok": True, "enforced": False})
    pin = str((request.get_json(silent=True) or {}).get("pin", ""))
    err = _check_token(pin)
    if err and err[1] == 429:
        return err
    return jsonify({"ok": err is None, "enforced": True})


DATA_DIR = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA_DIR, exist_ok=True)

# In-memory cache — survives between requests within same container
_portfolio_cache: dict = {}   # legacy — screener picks (kept for compat)
_live_cache:      dict = {}   # what investor actually holds on Kite
_picks_cache:     dict = {}   # screener recommendations this month
_advisory_cache:  dict = {}   # monthly Claude portfolio advisory
_signals_cache:   dict = {}
_fiidii_cache:    list = []
_perf_cache:      list = []   # daily performance snapshots
_history_cache:   list = []   # closed/realised trade history

# ── US portfolio caches ──────────────────────────────────────────
_us_live_cache:     dict = {}
_us_picks_cache:    dict = {}
_us_advisory_cache: dict = {}
_us_perf_cache:     list = []
_us_history_cache:  list = []

# ── Swing trading caches ─────────────────────────────────────────
_swing_candidates_cache: dict = {}   # today's scan candidates
_swing_live_cache:       list = []   # open swing positions
_swing_history_cache:    list = []   # closed swing trades
_swing_us_candidates_cache: dict = {}   # US swing scan candidates (manual execution)

PERF_FILE      = os.path.join(os.getenv("DATA_DIR", "/data"), "performance_history.json")
HISTORY_FILE   = os.path.join(os.getenv("DATA_DIR", "/data"), "trade_history.json")
US_LIVE_FILE     = os.path.join(os.getenv("DATA_DIR", "/data"), "us_portfolio_live.json")
US_PICKS_FILE    = os.path.join(os.getenv("DATA_DIR", "/data"), "us_portfolio_picks.json")
US_ADVISORY_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "us_monthly_advisory.json")
US_PERF_FILE     = os.path.join(os.getenv("DATA_DIR", "/data"), "us_performance_history.json")
US_HISTORY_FILE  = os.path.join(os.getenv("DATA_DIR", "/data"), "us_trade_history.json")

ADVISORY_FILE         = os.path.join(os.getenv("DATA_DIR", "/data"), "monthly_advisory.json")
REBALANCE_FILE        = os.path.join(os.getenv("DATA_DIR", "/data"), "rebalance_report.json")

_rebalance_cache: dict = {}

SWING_CANDIDATES_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_candidates.json")
# Every scan overwrote the file above, so what the scanner recommended on
# any past night was unrecoverable — which made the only honest test of
# the strategy, replaying real published levels against what the stocks
# then did, impossible. This keeps one dated row per scan.
SWING_CANDIDATES_ARCHIVE = os.path.join(os.getenv("DATA_DIR", "/data"),
                                        "swing_candidates_archive.json")
SWING_ARCHIVE_MAX_DAYS = 400   # ~18 months of scans; the volume is 5 GB
SWING_US_CANDIDATES_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_candidates_us.json")
SWING_LIVE_FILE       = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_live.json")
SWING_HISTORY_FILE    = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_history.json")
SWING_QUEUE_FILE      = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_queue.json")
INDIA_QUEUE_FILE      = os.path.join(os.getenv("DATA_DIR", "/data"), "india_queue.json")
SWING_SCAN_LOCK_FILE  = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_scan.lock")
SWING_SCAN_LOG_FILE   = os.path.join(os.getenv("DATA_DIR", "/data"), "swing_scan.log")
SWING_SCAN_TIMEOUT_SEC = 20 * 60  # matches swing_scanner.py's stale-lock cutoff

# Machine-wide lock for memory-heavy jobs (scanners, monthly screeners).
# Unset on Railway. On the 956 MB VPS the cron wrapper (deploy/vps/run_job.sh)
# holds it with flock(1) and this API takes the same flock(2) lock, so a
# dashboard-triggered scan cannot start on top of a monthly screener.
HEAVY_JOB_LOCK = os.getenv("HEAVY_JOB_LOCK", "")


def _load_json(path: str):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def _close_key(rec: dict) -> tuple:
    """Identity of a closed-trade record, for duplicate detection.

    Exit date is taken from whichever field the market uses — swing and
    US records carry exit_date, the India monthly book carries sell_date.
    """
    return (
        str(rec.get("ticker") or "").upper(),
        str(rec.get("exit_date") or rec.get("sell_date") or ""),
    )


def _close_date(rec: dict) -> str:
    """Exit date for sorting history, newest first. "Mark Exited" wrote
    exit_date only, so sorting on sell_date alone sank those trades to the
    bottom of the list whatever their date."""
    return str(rec.get("sell_date") or rec.get("exit_date") or "")


def _is_duplicate_close(history: list, rec: dict) -> bool:
    """True when this closed trade is already recorded.

    The dashboard's Mark Exited posts straight to the history endpoints,
    which appended blind. A double-tap, a retry after a slow response, or
    a browser resend therefore wrote the same sale twice, inflating the
    trade count and skewing every statistic built on it — win rate,
    average return, the attribution analysis.

    Matching is deliberately tight: same ticker, same exit date, and
    prices within 0.5%. A genuine second sale of the same stock on the
    same day is a different tranche at a different price (T1 and T2 are
    far apart by construction), so it survives. A resend is byte-for-byte
    identical and is always caught. Share count must match too when both
    records carry one.
    """
    key = _close_key(rec)
    if not key[0] or not key[1]:
        return False          # no date to compare — let it through

    def _close_enough(a, b) -> bool:
        try:
            a, b = float(a), float(b)
        except (TypeError, ValueError):
            return False
        if a == b:
            return True
        return b and abs(a - b) / abs(b) <= 0.005

    for t in history or []:
        if _close_key(t) != key:
            continue
        if not _close_enough(rec.get("sell_price"), t.get("sell_price")):
            continue
        if not _close_enough(rec.get("buy_price"), t.get("buy_price")):
            continue
        rs, ts = rec.get("shares"), t.get("shares")
        if rs is not None and ts is not None:
            try:
                if int(rs) != int(ts):
                    continue
            except (TypeError, ValueError):
                pass
        # Two DISTINCT broker order ids are two real fills, even when the
        # price and size match — a stop GTT can fill in equal tranches at
        # one price. _has_equivalent_manual_exit draws the same line, and
        # merging them would destroy a genuine trade rather than a copy.
        # An identical id is the same fill redelivered, which is a copy.
        rid, tid = str(rec.get("order_id") or ""), str(t.get("order_id") or "")
        if rid and tid and rid != tid:
            rec_manual = rid.startswith("MANUAL-")
            t_manual   = tid.startswith("MANUAL-")
            if not (rec_manual or t_manual):
                continue
        return True
    return False


def _sanitise(obj):
    """Recursively replace NaN/Infinity with None so JSON is valid for browsers."""
    import math
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitise(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitise(v) for v in obj]
    return obj


_last_save_error = None   # real reason the most recent _save_json failed


def _save_json(path: str, data):
    global _last_save_error
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Write to a temp file then atomically replace, so a failure (e.g. a
        # full volume) can't truncate the previous good file to nothing.
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)
        _last_save_error = None
        return True
    except Exception as e:
        _last_save_error = str(e)
        print(f"🚨 Could not save {path}: {e}")
        return False


def _find_latest_portfolio():
    patterns = [
        os.path.join(DATA_DIR, "portfolio_*.json"),
        "portfolio_*.json",
    ]
    files = []
    for p in patterns:
        files.extend(glob.glob(p))
    return sorted(set(files))[-1] if files else None


@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Upload-Token"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    # Live portfolio/queue/price data must never be served from any
    # browser or intermediary cache — stale positions mislead.
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.route("/portfolio/latest", methods=["GET", "OPTIONS"])
def latest_portfolio():
    # 1. Disk first (2 workers) — glob picks the newest portfolio file so a
    #    fresh monthly run shows on every refresh, not just the worker that
    #    ran the upload.
    path = _find_latest_portfolio()
    if path:
        data = _load_json(path)
        if data:
            return jsonify(_sanitise(data))

    # 2. Fall back to in-memory cache
    if _portfolio_cache:
        return jsonify(_sanitise(_portfolio_cache))

    return jsonify({"error": "No portfolio found. Run screener.py first."}), 404


@app.route("/fiidii/upload", methods=["POST", "OPTIONS"])
def upload_fiidii():
    """fii-collector POSTs its history here after every run.
    Merges incoming data with existing records so history survives API restarts.
    """
    global _fiidii_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        incoming = request.get_json(force=True)
        if not incoming:
            return jsonify({"error": "Empty payload"}), 400

        # Load existing data from disk to merge with
        path = os.path.join(DATA_DIR, "fiidii_history.json")
        existing = []
        if os.path.exists(path):
            try:
                with open(path) as f:
                    existing = json.load(f)
            except Exception:
                existing = []

        # Merge: build dict keyed by date, incoming overwrites existing for same date
        merged_by_date = {r["date"]: r for r in existing}
        for r in incoming:
            merged_by_date[r["date"]] = r

        # Sort descending by date, keep last 90 days
        merged = sorted(merged_by_date.values(), key=lambda r: r["date"], reverse=True)[:90]

        _fiidii_cache = merged
        _save_json(path, merged)
        print(f"✅ FII/DII merged: {len(incoming)} incoming + existing → {len(merged)} total records")
        return jsonify({"status": "ok", "records": len(merged)}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/signals/upload", methods=["POST", "OPTIONS"])
def upload_signals():
    """news-scanner / policy-scraper / llm-synth POST their signals here."""
    global _signals_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        if not data:
            return jsonify({"error": "Empty payload"}), 400
        # data should be like {"type": "news_signals", "payload": {...}}
        sig_type = data.get("type")
        payload  = data.get("payload")
        if not sig_type or payload is None:
            return jsonify({"error": "Need 'type' and 'payload' fields"}), 400
        _signals_cache[sig_type] = payload
        path = os.path.join(DATA_DIR, f"{sig_type}.json")
        _save_json(path, payload)
        # Also cache rebalance reports separately for fast retrieval
        if sig_type == "rebalance_report":
            global _rebalance_cache
            _rebalance_cache = payload
        print(f"✅ Signal received: {sig_type}")
        return jsonify({"status": "ok", "type": sig_type}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/portfolio/upload", methods=["POST", "OPTIONS"])
def upload_portfolio():
    """Screener POSTs its results here after every run."""
    global _portfolio_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200

    try:
        data = request.get_json(force=True)
        if not data:
            return jsonify({"error": "Empty payload"}), 400

        # Cache in memory (sanitised)
        _portfolio_cache = _sanitise(data)

        # Also persist to disk (best-effort)
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y%m")
        path = os.path.join(DATA_DIR, f"portfolio_{timestamp}.json")
        _save_json(path, data)

        print(f"✅ Portfolio received and cached ({len(str(data))} bytes)")
        return jsonify({"status": "ok", "saved_to": path}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/fiidii", methods=["GET"])
def fiidii():
    global _fiidii_cache
    # 1. Try in-memory cache first (most recent from collector POST)
    if _fiidii_cache:
        return jsonify(_fiidii_cache)
    # 2. Try disk
    for path in [
        os.path.join(DATA_DIR, "fiidii_history.json"),
        "fiidii_history.json",
        os.path.join(os.path.dirname(__file__), "fiidii_history.json"),
    ]:
        data = _load_json(path)
        if data:
            _fiidii_cache = data
            return jsonify(data)
    return jsonify([])


@app.route("/signals", methods=["GET"])
def signals():
    result = {}
    for name in ["policy_signals", "news_signals", "llm_synthesis",
                  "us_news_signals", "us_llm_synthesis", "swing_candidates",
                  "swing_news_sentiment", "monthly_earnings_sentiment",
                  "swing_sentiment_history",
                  # AI features (Tier 1 & 2)
                  "ai_attribution", "ai_holdings_events", "ai_earnings"]:
        # Disk first — with 2 gunicorn workers the in-memory cache goes
        # stale on whichever worker didn't receive the upload, so a signal
        # written by the scanner/AI crons must be re-read from the shared
        # disk file or the dashboard shows old data on ~half its refreshes.
        found = False
        for path in [
            os.path.join(DATA_DIR, f"{name}.json"),
            f"{name}.json",
            os.path.join(os.path.dirname(__file__), f"{name}.json"),
        ]:
            data = _load_json(path)
            if data:
                result[name] = data
                _signals_cache[name] = data
                found = True
                break
        # Fall back to in-memory only if nothing on disk (e.g. first run
        # before anything was persisted)
        if not found and name in _signals_cache:
            result[name] = _signals_cache[name]
    return jsonify(result)



# ─────────────────────────────────────────────
# LIVE POSITIONS — what investor holds on Kite
# ─────────────────────────────────────────────

@app.route("/portfolio/live", methods=["GET", "OPTIONS"])
def live_portfolio():
    """Return what the investor actually holds on Kite right now."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    # Always read from disk — multi-instance safe
    live = _read_live_ind()
    if live:
        return jsonify(_sanitise(live))
    return jsonify({})


@app.route("/portfolio/live/upload", methods=["POST", "OPTIONS"])
def upload_live_portfolio():
    """
    Update live positions — called when investor buys/sells on Kite.
    Dashboard Mark as Bought/Sold buttons POST here.
    """
    global _live_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        if not data:
            return jsonify({"error": "Empty payload"}), 400
        _live_cache = _sanitise(data)
        path = os.path.join(DATA_DIR, "portfolio_live.json")
        _save_json(path, data)
        print(f"✅ Live portfolio updated — {sum(len(b.get('stocks',[])) for b in data.values())} positions")
        return jsonify({"status": "ok", "saved_to": path}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _read_live_ind():
    """Always read from disk — single source of truth, multi-instance safe."""
    path = os.path.join(DATA_DIR, "portfolio_live.json")
    data = _load_json(path)
    result = data if isinstance(data, dict) else {}
    global _live_cache
    _live_cache = result
    return result


def _write_live_ind(data):
    global _live_cache
    sanitised = _sanitise(data)
    path = os.path.join(DATA_DIR, "portfolio_live.json")
    if not _save_json(path, sanitised):
        raise RuntimeError(f"Failed to write India live portfolio to {path}")
    _live_cache = sanitised


@app.route("/portfolio/live/add", methods=["POST", "OPTIONS"])
def add_live_ind():
    """Append a single stock to the India live portfolio. Atomic — server is
    the single source of truth, so the client never overwrites the whole list."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        stock = request.get_json(force=True)
        ticker = (stock or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "stock must include a 'ticker'"}), 400
        live = _read_live_ind()
        for b in live.values():
            if any(s.get("ticker") == ticker for s in b.get("stocks", [])):
                return jsonify({"status": "exists", "ticker": ticker}), 200
        live.setdefault("top_picks", {"label": "Monthly Top Picks", "stocks": []})
        live["top_picks"].setdefault("stocks", []).append(stock)
        _write_live_ind(live)
        total = sum(len(b.get("stocks", [])) for b in live.values())
        print(f"✅ India live: added {ticker} ({total} holdings)")
        return jsonify({"status": "ok", "ticker": ticker, "holdings": total})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/portfolio/live/remove", methods=["POST", "OPTIONS"])
def remove_live_ind():
    """Remove a single ticker from the India live portfolio. Atomic."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        ticker = (request.get_json(force=True) or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "must include a 'ticker'"}), 400
        live = _read_live_ind()
        for b in live.values():
            if b.get("stocks"):
                b["stocks"] = [s for s in b["stocks"] if s.get("ticker") != ticker]
        _write_live_ind(live)
        total = sum(len(b.get("stocks", [])) for b in live.values())
        print(f"✅ India live: removed {ticker} ({total} holdings)")
        return jsonify({"status": "ok", "ticker": ticker, "holdings": total})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────
# SCREENER PICKS — monthly recommendations
# ─────────────────────────────────────────────

@app.route("/portfolio/picks", methods=["GET", "OPTIONS"])
def picks_portfolio():
    """Return this month's screener recommendations."""
    global _picks_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    # Disk first (2 workers) so a fresh monthly run shows on every refresh
    path = os.path.join(DATA_DIR, "portfolio_picks.json")
    data = _load_json(path)
    if data:
        _picks_cache = data
        return jsonify(_sanitise(data))
    if _picks_cache:
        return jsonify(_sanitise(_picks_cache))
    return jsonify({"error": "No picks found. Run screener.py first."}), 404


@app.route("/portfolio/picks/upload", methods=["POST", "OPTIONS"])
def upload_picks():
    """Screener POSTs recommendations here — does NOT overwrite live positions."""
    global _picks_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        if not data:
            return jsonify({"error": "Empty payload"}), 400
        _picks_cache = _sanitise(data)
        path = os.path.join(DATA_DIR, "portfolio_picks.json")
        _save_json(path, data)
        print(f"✅ Screener picks saved — {sum(len(b.get('stocks',[])) for b in data.values())} picks")
        return jsonify({"status": "ok", "saved_to": path}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────
# SWAP RECOMMENDATIONS — compare live vs picks
# ─────────────────────────────────────────────

@app.route("/portfolio/swap", methods=["GET", "OPTIONS"])
def swap_recommendations():
    """
    Compare live positions vs screener picks bucket by bucket.
    Returns swap recommendations: which stocks to sell and which to buy.
    Logic:
      - For each bucket, compare live stocks vs pick stocks
      - If screener picked the same stock → KEEP
      - If screener picked a different stock → SWAP recommendation
      - Score difference drives conviction (HIGH/MEDIUM/LOW)
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        # Load both
        live_data  = _live_cache  or _load_json(os.path.join(DATA_DIR, "portfolio_live.json"))
        picks_data = _picks_cache or _load_json(os.path.join(DATA_DIR, "portfolio_picks.json"))

        if not live_data:
            return jsonify({"error": "No live portfolio"}), 404
        if not picks_data:
            return jsonify({"error": "No screener picks"}), 404

        swaps   = []
        keeps   = []

        for bucket_key in set(list(live_data.keys()) + list(picks_data.keys())):
            live_bucket  = live_data.get(bucket_key,  {})
            picks_bucket = picks_data.get(bucket_key, {})

            live_tickers  = {s["ticker"]: s for s in live_bucket.get("stocks",  [])}
            picks_tickers = {s["ticker"]: s for s in picks_bucket.get("stocks", [])}

            bucket_label = live_bucket.get("label") or picks_bucket.get("label") or bucket_key

            # Stocks in live that are also in picks → KEEP
            for ticker, s in live_tickers.items():
                if ticker in picks_tickers:
                    keeps.append({
                        "bucket":       bucket_label,
                        "ticker":       ticker,
                        "name":         s.get("name", ticker),
                        "action":       "KEEP",
                        "reason":       "Screener picked again this month",
                        "live_score":   s.get("final_score"),
                        "pick_score":   picks_tickers[ticker].get("final_score"),
                    })

            # Stocks in picks but NOT in live → potential BUY
            new_picks = [t for t in picks_tickers if t not in live_tickers]
            # Stocks in live but NOT in picks → potential SELL
            dropped   = [t for t in live_tickers if t not in picks_tickers]

            # Match dropped vs new_picks by bucket slot
            for i, drop_ticker in enumerate(dropped):
                drop_stock = live_tickers[drop_ticker]
                if i < len(new_picks):
                    new_ticker = new_picks[i]
                    new_stock  = picks_tickers[new_ticker]
                    score_diff = (new_stock.get("final_score", 50) or 50) - (drop_stock.get("final_score", 50) or 50)
                    conviction = "HIGH" if score_diff > 15 else "MEDIUM" if score_diff > 5 else "LOW"
                    swaps.append({
                        "bucket":           bucket_label,
                        "action":           "SWAP",
                        "conviction":       conviction,
                        "sell_ticker":      drop_ticker,
                        "sell_name":        drop_stock.get("name", drop_ticker),
                        "sell_score":       drop_stock.get("final_score"),
                        "sell_buy_price":   drop_stock.get("price"),
                        "sell_shares":      drop_stock.get("approx_shares"),
                        "sell_stop_loss":   drop_stock.get("stop_loss_price"),
                        "buy_ticker":       new_ticker,
                        "buy_name":         new_stock.get("name", new_ticker),
                        "buy_score":        new_stock.get("final_score"),
                        "buy_price":        new_stock.get("price"),
                        "buy_shares":       new_stock.get("approx_shares"),
                        "buy_stop_loss":    new_stock.get("stop_loss_price"),
                        "score_improvement": round(score_diff, 1),
                        "reason":           (
                            f"{new_stock.get('name', new_ticker)} scores "
                            f"{new_stock.get('final_score','?'):.1f} vs "
                            f"{drop_stock.get('name', drop_ticker)}'s "
                            f"{drop_stock.get('final_score','?'):.1f} "
                            f"(+{score_diff:.1f} pts improvement)"
                        ),
                    })
                else:
                    # Dropped with no replacement — screener found fewer stocks
                    swaps.append({
                        "bucket":       bucket_label,
                        "action":       "HOLD_NO_REPLACEMENT",
                        "conviction":   "LOW",
                        "sell_ticker":  drop_ticker,
                        "sell_name":    drop_stock.get("name", drop_ticker),
                        "reason":       "Screener found no replacement — hold current position",
                    })

            # New picks with no dropped stock — new addition
            for new_ticker in new_picks[len(dropped):]:
                new_stock = picks_tickers[new_ticker]
                swaps.append({
                    "bucket":      bucket_label,
                    "action":      "NEW_BUY",
                    "conviction":  "MEDIUM",
                    "buy_ticker":  new_ticker,
                    "buy_name":    new_stock.get("name", new_ticker),
                    "buy_score":   new_stock.get("final_score"),
                    "buy_price":   new_stock.get("price"),
                    "buy_shares":  new_stock.get("approx_shares"),
                    "buy_stop_loss": new_stock.get("stop_loss_price"),
                    "reason":      "New screener pick — no existing position in this slot",
                })

        from datetime import datetime
        return jsonify({
            "generated":  datetime.now().strftime("%d %B %Y, %H:%M IST"),
            "swaps":      swaps,
            "keeps":      keeps,
            "total_swaps": len([s for s in swaps if s["action"] == "SWAP"]),
            "total_new":   len([s for s in swaps if s["action"] == "NEW_BUY"]),
            "total_keeps": len(keeps),
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/portfolio/advisory", methods=["GET", "OPTIONS"])
def get_advisory():
    """Monthly Claude portfolio advisory — generated by screener.py."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    global _advisory_cache
    data = _load_json(ADVISORY_FILE)   # disk first (2 workers)
    if data:
        _advisory_cache = data
        return jsonify(_sanitise(data))
    if _advisory_cache:
        return jsonify(_sanitise(_advisory_cache))
    return jsonify({"error": "No advisory yet. Run screener.py first."}), 404


@app.route("/portfolio/advisory/upload", methods=["POST", "OPTIONS"])
def upload_advisory():
    """Screener POSTs monthly advisory here after generation."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    global _advisory_cache
    try:
        data = request.get_json(force=True)
        _advisory_cache = _sanitise(data)
        _save_json(ADVISORY_FILE, _advisory_cache)
        print(f"✅ Monthly advisory saved — action: {data.get('action','?')}")
        return jsonify({"status": "ok", "action": data.get("action", "?")}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/rebalance/report", methods=["GET", "OPTIONS"])
def get_rebalance_report():
    """Latest rebalancer.py report — HOLD/TRIM/EXIT decisions for live holdings."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    global _rebalance_cache
    data = _load_json(REBALANCE_FILE)   # disk first (2 workers)
    if data:
        _rebalance_cache = data
        return jsonify(_sanitise(data))
    if _rebalance_cache:
        return jsonify(_sanitise(_rebalance_cache))
    return jsonify({"error": "No rebalance report yet. Run rebalancer.py first."}), 404


@app.route("/prices", methods=["GET"])
def prices():
    """
    Fetch live prices for all stocks in the current portfolio.
    Called by the dashboard every 5 minutes.
    Returns: { "MAHABANK.NS": {"price": 80.10, "change_pct": 3.6, "ts": "..."}, ... }
    """
    try:
        import yfinance as yf
        import math
        from datetime import datetime

        # Get tickers from LIVE portfolio (what user actually holds), not screener picks
        port = _live_cache
        if not port:
            live_path = os.path.join(DATA_DIR, "portfolio_live.json")
            port = _load_json(live_path) or {}
        if not port:
            # Fall back to screener picks only if no live portfolio exists yet
            port = _portfolio_cache
            if not port:
                latest = _find_latest_portfolio()
                if latest:
                    port = _load_json(latest) or {}
                    port = _sanitise(port)

        tickers = []
        seen: set = set()
        for bucket in (port or {}).values():
            for s in bucket.get("stocks", []):
                t = s.get("ticker")
                if t and t not in seen:
                    tickers.append(t)
                    seen.add(t)

        if not tickers:
            return jsonify({"error": "No portfolio loaded", "prices": {}})

        result = {}
        ts = datetime.now().strftime("%H:%M")

        # FIX: Use fast_info which carries regularMarketChangePercent —
        # this is the official day-change field Yahoo populates correctly
        # both during AND after market hours (like Groww/Kite).
        # The old batch yf.download(period="2d") approach computed change
        # from two daily closes which both equal today's close after hours
        # → showing 0.00% incorrectly.
        for ticker in tickers:
            try:
                stock  = yf.Ticker(ticker)
                fi     = stock.fast_info

                price  = getattr(fi, "last_price", None)
                prev   = getattr(fi, "previous_close", None)

                # fast_info fallback → info dict
                if price is None or (isinstance(price, float) and math.isnan(float(price))):
                    info  = stock.info
                    price = info.get("regularMarketPrice") or info.get("currentPrice")
                    prev  = info.get("regularMarketPreviousClose") or info.get("previousClose")

                if price is None:
                    continue

                price = round(float(price), 2)
                prev  = round(float(prev),  2) if prev else price
                change_pct = round(((price - prev) / prev) * 100, 2) if prev else 0

                result[ticker] = {"price": price, "change_pct": change_pct, "ts": ts}

            except Exception as e:
                print(f"  ⚠️  Price fetch failed for {ticker}: {e}")

        return jsonify({"prices": result, "ts": ts, "count": len(result)})

    except Exception as e:
        return jsonify({"error": str(e), "prices": {}})


@app.route("/market", methods=["GET"])
def market():
    """
    Fetch 9 live market indicators for the dashboard overview strip.
    Called every 5 minutes. Uses fast_info for correct day-change % at all hours.
    Returns: { "indicators": [...], "ts": "HH:MM" }
    """
    try:
        import yfinance as yf
        import math
        from datetime import datetime

        TICKERS = [
            # (key,           ticker,      label,        type,     unit  )
            ("sp500",         "^GSPC",     "S&P 500",    "index",  ""    ),
            ("sensex",        "^BSESN",    "Sensex",     "index",  ""    ),
            ("nifty50",       "^NSEI",     "Nifty 50",   "index",  ""    ),
            ("niftybank",     "^NSEBANK",  "Nifty Bank", "index",  ""    ),
            ("nifty500",      "^CRSLDX",   "Nifty 500",  "index",  ""    ),
            ("niftypharma",   "NIFTY_PHARMA.NS", "Nifty Pharma", "index", ""),
            ("bitcoin",       "BTC-USD",   "Bitcoin",    "crypto", "$"   ),
            ("gold",          "GOLDBEES.NS","Gold",       "commodity", "₹/10g"),
            ("silver",        "SILVERBEES.NS","Silver",   "commodity", "₹/kg"),
            ("crude",         "BZ=F",      "Brent Crude","commodity", "$/bbl"),
            ("usdinr",        "INR=X",     "USD/INR",    "forex",  "₹"   ),
            ("eurinr",        "EURINR=X",  "EUR/INR",    "forex",  "₹"   ),
        ]

        # Fetch USD/INR once for commodity conversion (crude)
        usd_inr = 84.0  # fallback
        try:
            fx = yf.Ticker("INR=X")
            fx_price = getattr(fx.fast_info, "last_price", None)
            if fx_price and not math.isnan(float(fx_price)):
                usd_inr = float(fx_price)
        except Exception:
            pass

        ts         = datetime.now().strftime("%H:%M")
        indicators = []

        for key, ticker, label, kind, unit in TICKERS:
            try:
                stock = yf.Ticker(ticker)
                fi    = stock.fast_info

                price = getattr(fi, "last_price", None)
                prev  = getattr(fi, "previous_close", None)

                if price is None or (isinstance(price, float) and math.isnan(float(price))):
                    info  = stock.info
                    price = info.get("regularMarketPrice") or info.get("currentPrice")
                    prev  = info.get("regularMarketPreviousClose") or info.get("previousClose")

                if price is None:
                    continue

                price = float(price)
                prev  = float(prev) if prev else price
                change_pct = round(((price - prev) / prev) * 100, 2) if prev else 0

                # Convert/scale prices to display units
                disp_price = price
                if key == "gold":
                    # GOLDBEES.NS: 1 unit = ~0.01g gold → ×1000 = ₹/10g (MCX-linked)
                    disp_price = round(price * 1000, 0)
                    unit = "₹/10g"
                elif key == "silver":
                    # SILVERBEES.NS: 1 unit = ~1g silver → ×1000 = ₹/kg (MCX-linked)
                    disp_price = round(price * 1000, 0)
                    unit = "₹/kg"
                elif key == "bitcoin":
                    disp_price = round(price, 0)
                elif key in ("usdinr", "eurinr"):
                    disp_price = round(price, 2)
                elif key in ("sensex", "niftybank", "nifty500", "niftypharma"):
                    disp_price = round(price, 2)
                elif key == "nifty50":
                    disp_price = round(price, 2)
                else:
                    disp_price = round(price, 2)

                indicators.append({
                    "key":        key,
                    "label":      label,
                    "price":      disp_price,
                    "change_pct": change_pct,
                    "unit":       unit,
                    "type":       kind,
                })

            except Exception as e:
                print(f"  ⚠️  Market fetch failed for {ticker}: {e}")

        return jsonify({"indicators": indicators, "ts": ts, "usd_inr": round(usd_inr, 2)})

    except Exception as e:
        return jsonify({"error": str(e), "indicators": []})


@app.route("/portfolio/history", methods=["GET"])
def portfolio_history_get():
    """Returns all closed/realised trade records."""
    global _history_cache
    loaded = _load_json(HISTORY_FILE)   # disk = source of truth (2 workers)
    _history_cache = loaded if isinstance(loaded, list) else []
    return jsonify({"trades": _sanitise(_history_cache), "count": len(_history_cache)})


@app.route("/portfolio/history/upload", methods=["POST", "OPTIONS"])
def portfolio_history_upload():
    """
    Dashboard POSTs a closed trade record here when a stock is sold.
    Body: single record { ticker, ... } to append
          OR empty list [] to clear all history
    """
    global _history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        rec = request.get_json(force=True)

        # Support clearing: POST [] wipes history
        if isinstance(rec, list):
            _history_cache = rec  # [] = clear, or full list = replace
            _save_json(HISTORY_FILE, _history_cache)
            return jsonify({"ok": True, "total": len(_history_cache), "action": "replaced"})

        if not rec.get("ticker"):
            return jsonify({"error": "ticker required"}), 400

        if not _history_cache:
            loaded = _load_json(HISTORY_FILE)
            _history_cache = loaded if isinstance(loaded, list) else []

        if _is_duplicate_close(_history_cache, rec):
            return jsonify({"ok": True, "duplicate": True,
                            "total": len(_history_cache),
                            "note": "already recorded — not appended"})

        _history_cache.append(rec)
        _history_cache.sort(key=_close_date, reverse=True)
        _save_json(HISTORY_FILE, _history_cache)
        return jsonify({"ok": True, "total": len(_history_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/performance", methods=["GET"])
def performance_get():
    """
    Returns daily performance history for portfolio vs Nifty50 vs Nifty500.
    Each record: { date, portfolio_pct, nifty50_pct, nifty500_pct }
    """
    global _perf_cache
    loaded = _load_json(PERF_FILE)   # disk = source of truth (2 workers)
    _perf_cache = loaded if isinstance(loaded, list) else []
    return jsonify({"history": _sanitise(_perf_cache), "count": len(_perf_cache)})


@app.route("/performance/upload", methods=["POST", "OPTIONS"])
def performance_upload():
    """
    Alerter posts EOD snapshot here after market close.
    Body: { date, portfolio_pct, nifty50_pct, nifty500_pct }
    Upserts by date (one record per calendar day).
    """
    global _perf_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        rec = request.get_json(force=True)
        date_str = rec.get("date")
        if not date_str:
            return jsonify({"error": "date required"}), 400

        if not _perf_cache:
            loaded = _load_json(PERF_FILE)
            _perf_cache = loaded if isinstance(loaded, list) else []

        # Upsert — replace existing record for same date
        _perf_cache = [r for r in _perf_cache if r.get("date") != date_str]
        _perf_cache.append(rec)
        _perf_cache.sort(key=lambda r: r.get("date", ""))

        _save_json(PERF_FILE, _perf_cache)
        return jsonify({"ok": True, "date": date_str, "total": len(_perf_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# ════════════════════════════════════════════════════════════════
#  US PORTFOLIO ENDPOINTS
# ════════════════════════════════════════════════════════════════

@app.route("/us/portfolio/live", methods=["GET", "OPTIONS"])
def us_portfolio_live_get():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    return jsonify(_sanitise(_read_live_us()))


@app.route("/us/portfolio/live/upload", methods=["POST", "OPTIONS"])
def us_portfolio_live_upload():
    global _us_live_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        _us_live_cache = data
        _save_json(US_LIVE_FILE, data)
        return jsonify({"status": "ok", "buckets": len(data)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _read_live_us():
    """Always read from disk — single source of truth, multi-instance safe."""
    data = _load_json(US_LIVE_FILE)
    result = data if isinstance(data, dict) else {}
    global _us_live_cache
    _us_live_cache = result
    return result


def _write_live_us(data):
    global _us_live_cache
    sanitised = _sanitise(data)
    if not _save_json(US_LIVE_FILE, sanitised):
        raise RuntimeError(f"Failed to write US live portfolio to {US_LIVE_FILE}")
    _us_live_cache = sanitised


@app.route("/us/portfolio/live/add", methods=["POST", "OPTIONS"])
def add_live_us():
    """Append a single stock to the US live portfolio. Atomic — server owns
    the list so concurrent/stale clients can't wipe earlier additions."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        stock = request.get_json(force=True)
        ticker = (stock or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "stock must include a 'ticker'"}), 400
        live = _read_live_us()
        for b in live.values():
            if any(s.get("ticker") == ticker for s in b.get("stocks", [])):
                return jsonify({"status": "exists", "ticker": ticker}), 200
        live.setdefault("top_picks", {"label": "Monthly Top Picks", "stocks": []})
        live["top_picks"].setdefault("stocks", []).append(stock)
        _write_live_us(live)
        total = sum(len(b.get("stocks", [])) for b in live.values())
        print(f"✅ US live: added {ticker} ({total} holdings)")
        return jsonify({"status": "ok", "ticker": ticker, "holdings": total})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/portfolio/live/remove", methods=["POST", "OPTIONS"])
def remove_live_us():
    """Remove a single ticker from the US live portfolio. Atomic."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        ticker = (request.get_json(force=True) or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "must include a 'ticker'"}), 400
        live = _read_live_us()
        for b in live.values():
            if b.get("stocks"):
                b["stocks"] = [s for s in b["stocks"] if s.get("ticker") != ticker]
        _write_live_us(live)
        total = sum(len(b.get("stocks", [])) for b in live.values())
        print(f"✅ US live: removed {ticker} ({total} holdings)")
        return jsonify({"status": "ok", "ticker": ticker, "holdings": total})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/portfolio/picks", methods=["GET", "OPTIONS"])
def us_portfolio_picks_get():
    global _us_picks_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    loaded = _load_json(US_PICKS_FILE)   # disk = source of truth (2 workers)
    _us_picks_cache = loaded if isinstance(loaded, dict) else {}
    return jsonify(_sanitise(_us_picks_cache))


@app.route("/us/portfolio/picks/upload", methods=["POST", "OPTIONS"])
def us_portfolio_picks_upload():
    global _us_picks_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        _us_picks_cache = data
        _save_json(US_PICKS_FILE, data)
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/portfolio/swap", methods=["GET", "OPTIONS"])
def us_portfolio_swap():
    """Compare US live vs picks and return SWAP/KEEP/NEW BUY recommendations."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        live  = _us_live_cache  or (_load_json(US_LIVE_FILE)  or {})
        picks = _us_picks_cache or (_load_json(US_PICKS_FILE) or {})
        if not live or not picks:
            return jsonify({"swaps": [], "message": "Portfolio or picks not loaded"})

        swaps = []
        for bk, pick_bucket in picks.items():
            live_bucket  = live.get(bk, {})
            live_stocks  = {s["ticker"]: s for s in live_bucket.get("stocks", [])}
            pick_stocks  = {s["ticker"]: s for s in pick_bucket.get("stocks", [])}

            for ticker, ps in pick_stocks.items():
                if ticker not in live_stocks:
                    # Find lowest-scoring live stock in same bucket
                    if live_stocks:
                        worst = min(live_stocks.values(), key=lambda x: x.get("final_score", 0))
                        score_diff = ps.get("final_score", 0) - worst.get("final_score", 0)
                        conviction = "HIGH" if score_diff >= 20 else "MEDIUM" if score_diff >= 10 else "LOW"
                        swaps.append({
                            "action": "SWAP", "bucket": bk,
                            "sell_ticker": worst["ticker"], "sell_name": worst.get("name",""),
                            "sell_score": worst.get("final_score", 0),
                            "buy_ticker": ticker, "buy_name": ps.get("name",""),
                            "buy_score": ps.get("final_score", 0),
                            "score_diff": round(score_diff, 1),
                            "conviction": conviction,
                        })
                    else:
                        swaps.append({
                            "action": "NEW BUY", "bucket": bk,
                            "buy_ticker": ticker, "buy_name": ps.get("name",""),
                            "buy_score": ps.get("final_score", 0),
                            "conviction": "HIGH",
                        })

            for ticker, ls in live_stocks.items():
                if ticker in pick_stocks:
                    swaps.append({
                        "action": "KEEP", "bucket": bk,
                        "ticker": ticker, "name": ls.get("name",""),
                        "score": ls.get("final_score", 0),
                    })

        return jsonify({"swaps": _sanitise(swaps), "count": len(swaps)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/advisory", methods=["GET", "OPTIONS"])
def us_advisory_get():
    """Monthly US tech/semi screener advisory — generated by screener_us.py."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    global _us_advisory_cache
    data = _load_json(US_ADVISORY_FILE)   # disk first (2 workers)
    if data:
        _us_advisory_cache = data
        return jsonify(_sanitise(data))
    if _us_advisory_cache:
        return jsonify(_sanitise(_us_advisory_cache))
    return jsonify({"error": "No US advisory yet. Run screener_us.py first."}), 404


@app.route("/us/advisory/upload", methods=["POST", "OPTIONS"])
def us_advisory_upload():
    """Screener POSTs monthly US advisory here after generation."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    global _us_advisory_cache
    try:
        data = request.get_json(force=True)
        _us_advisory_cache = _sanitise(data)
        _save_json(US_ADVISORY_FILE, _us_advisory_cache)
        print(f"✅ US monthly advisory saved — action: {data.get('action','?')}")
        return jsonify({"status": "ok", "action": data.get("action", "?")})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/price", methods=["GET"])
def single_price():
    """Fetch live price for any single ticker. GET /price?ticker=STX"""
    try:
        import yfinance as yf, math
        ticker = request.args.get("ticker", "").strip().upper()
        if not ticker:
            return jsonify({"error": "ticker param required"}), 400
        info = yf.Ticker(ticker).fast_info
        p = getattr(info, "last_price", None) or getattr(info, "regular_market_price", None)
        chg = getattr(info, "regular_market_change_percent", None)
        prev = getattr(info, "previous_close", None)
        if p is None or math.isnan(float(p)):
            return jsonify({"error": f"No price data for {ticker}"}), 404
        if (not chg or math.isnan(float(chg))) and prev:
            chg = (float(p) - float(prev)) / float(prev) * 100
        return jsonify({
            "ticker": ticker,
            "price": round(float(p), 2),
            "change_pct": round(float(chg) if chg and not math.isnan(float(chg)) else 0, 2),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/prices", methods=["GET"])
def us_prices():
    """Fetch live USD prices for all US portfolio stocks."""
    try:
        import yfinance as yf
        import math
        from datetime import datetime

        port = _us_live_cache or (_load_json(US_LIVE_FILE) or {})
        tickers = []
        for bucket in port.values():
            for s in bucket.get("stocks", []):
                t = s.get("ticker")
                if t:
                    tickers.append(t)

        if not tickers:
            return jsonify({"error": "No US portfolio loaded", "prices": {}})

        result = {}
        ts = datetime.now().strftime("%H:%M")

        for ticker in tickers:
            try:
                fi    = yf.Ticker(ticker).fast_info
                price = getattr(fi, "last_price",     None)
                prev  = getattr(fi, "previous_close", None)
                if price is None:
                    info  = yf.Ticker(ticker).info
                    price = info.get("regularMarketPrice") or info.get("currentPrice")
                    prev  = info.get("regularMarketPreviousClose") or info.get("previousClose")
                if price is None:
                    continue
                price = round(float(price), 2)
                prev  = round(float(prev), 2) if prev else price
                change_pct = round(((price - prev) / prev) * 100, 2) if prev else 0
                result[ticker] = {"price": price, "change_pct": change_pct, "ts": ts}
            except Exception as e:
                print(f"  ⚠️  US price fetch failed for {ticker}: {e}")

        return jsonify({"prices": result, "ts": ts, "count": len(result)})
    except Exception as e:
        return jsonify({"error": str(e), "prices": {}})


@app.route("/us/performance", methods=["GET"])
def us_performance_get():
    global _us_perf_cache
    loaded = _load_json(US_PERF_FILE)   # disk = source of truth (2 workers)
    _us_perf_cache = loaded if isinstance(loaded, list) else []
    return jsonify({"history": _sanitise(_us_perf_cache), "count": len(_us_perf_cache)})


@app.route("/us/performance/upload", methods=["POST", "OPTIONS"])
def us_performance_upload():
    global _us_perf_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        rec = request.get_json(force=True)
        date_str = rec.get("date")
        if not date_str:
            return jsonify({"error": "date required"}), 400
        if not _us_perf_cache:
            loaded = _load_json(US_PERF_FILE)
            _us_perf_cache = loaded if isinstance(loaded, list) else []
        _us_perf_cache = [r for r in _us_perf_cache if r.get("date") != date_str]
        _us_perf_cache.append(rec)
        _us_perf_cache.sort(key=lambda r: r.get("date", ""))
        _save_json(US_PERF_FILE, _us_perf_cache)
        return jsonify({"ok": True, "date": date_str, "total": len(_us_perf_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/us/portfolio/history", methods=["GET"])
def us_portfolio_history_get():
    global _us_history_cache
    loaded = _load_json(US_HISTORY_FILE)   # disk = source of truth (2 workers)
    _us_history_cache = loaded if isinstance(loaded, list) else []
    return jsonify({"trades": _sanitise(_us_history_cache), "count": len(_us_history_cache)})


@app.route("/us/portfolio/history/upload", methods=["POST", "OPTIONS"])
def us_portfolio_history_upload():
    global _us_history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        rec = request.get_json(force=True)

        # Support clearing: POST [] wipes history
        if isinstance(rec, list):
            _us_history_cache = rec
            _save_json(US_HISTORY_FILE, _us_history_cache)
            return jsonify({"ok": True, "total": len(_us_history_cache), "action": "replaced"})

        if not rec.get("ticker"):
            return jsonify({"error": "ticker required"}), 400
        if not _us_history_cache:
            loaded = _load_json(US_HISTORY_FILE)
            _us_history_cache = loaded if isinstance(loaded, list) else []
        if _is_duplicate_close(_us_history_cache, rec):
            return jsonify({"ok": True, "duplicate": True,
                            "total": len(_us_history_cache),
                            "note": "already recorded — not appended"})

        _us_history_cache.append(rec)
        _us_history_cache.sort(key=_close_date, reverse=True)
        _save_json(US_HISTORY_FILE, _us_history_cache)
        return jsonify({"ok": True, "total": len(_us_history_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/health", methods=["GET"])
def health():
    portfolio_path = _find_latest_portfolio()
    return jsonify({
        "status":        "ok",
        "portfolio":     os.path.basename(portfolio_path) if portfolio_path else None,
        "cached":        bool(_portfolio_cache),
        "data_dir":      DATA_DIR,
        "data_dir_exists": os.path.exists(DATA_DIR),
    })


@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "name":      "Indian Stock Screener API",
        "endpoints": [
            "GET  /portfolio/latest",
            "POST /portfolio/upload",
            "GET  /fiidii",
            "GET  /signals",
            "GET  /health",
        ],
    })



# ═══════════════════════════════════════════════════════════
# SWING TRADING ENDPOINTS
# ═══════════════════════════════════════════════════════════

# ── GET /swing/candidates ────────────────────────────────────────
@app.route("/swing/candidates", methods=["GET", "OPTIONS"])
def swing_candidates_get():
    """Today's swing trade candidates from swing_scanner.py."""
    global _swing_candidates_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    # Always read from disk — with 2 gunicorn workers, an upload updates
    # one worker's memory + the shared disk file, so the other worker must
    # re-read disk or it serves stale candidates forever (the "refresh
    # shows yesterday's picks" bug).
    loaded = _load_json(SWING_CANDIDATES_FILE)
    if loaded:
        _swing_candidates_cache = loaded
    return jsonify(_sanitise(_swing_candidates_cache or {
        "candidates": [],
        "generated_at": None,
        "total_candidates": 0,
    }))


# ── POST /swing/candidates/upload ────────────────────────────────
def _archive_candidates(data: dict) -> bool:
    """Keep one dated snapshot per scan, so recommendations stay testable.

    Only the levels a trade is judged against are kept — ticker, score,
    the entry limit, stop and both targets. The full candidate record
    carries signal breakdowns and red-team prose that would bloat the
    archive without helping replay an outcome.

    A scan that runs twice in one evening replaces that date's row
    rather than adding a second, so a manual re-run does not look like
    two days of recommendations.
    """
    cands = (data or {}).get("candidates") or []
    if not cands:
        return False                      # a zero-candidate night is not a record
    from datetime import datetime
    day = str(data.get("scan_date") or data.get("date")
              or datetime.now().strftime("%Y-%m-%d"))[:10]
    row = {
        "scan_date": day,
        "regime": (data.get("market_regime") or {}).get("bullish"),
        "candidates": [{
            "ticker":      c.get("ticker"),
            "score":       c.get("score"),
            "conviction":  c.get("conviction"),
            "sector":      c.get("sector"),
            "current_price": c.get("current_price"),
            "limit_price": c.get("limit_price"),
            "stop_loss":   c.get("stop_loss"),
            "target1":     c.get("target1"),
            "target2":     c.get("target2"),
            "rr_ratio":    c.get("rr_ratio"),
        } for c in cands],
    }
    archive = _load_json(SWING_CANDIDATES_ARCHIVE)
    archive = archive if isinstance(archive, list) else []
    archive = [r for r in archive if r.get("scan_date") != day]
    archive.append(row)
    archive.sort(key=lambda r: r.get("scan_date", ""))
    if len(archive) > SWING_ARCHIVE_MAX_DAYS:
        archive = archive[-SWING_ARCHIVE_MAX_DAYS:]
    return bool(_save_json(SWING_CANDIDATES_ARCHIVE, archive))


@app.route("/swing/candidates/archive", methods=["GET", "OPTIONS"])
def swing_candidates_archive_get():
    """Past scans, newest first. ?days=N or ?since=YYYY-MM-DD to narrow.

    Feeds backtest.py — the levels here were published before the bars
    that judge them existed, so a replay has no look-ahead.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200
    archive = _load_json(SWING_CANDIDATES_ARCHIVE)
    archive = archive if isinstance(archive, list) else []
    since = request.args.get("since", "")
    if since:
        archive = [r for r in archive if r.get("scan_date", "") >= since]
    try:
        days = int(request.args.get("days", 0))
    except ValueError:
        days = 0
    if days > 0:
        archive = archive[-days:]
    return jsonify(_sanitise({
        "scans": list(reversed(archive)),
        "count": len(archive),
        "oldest": archive[0]["scan_date"] if archive else None,
        "newest": archive[-1]["scan_date"] if archive else None,
    }))


@app.route("/swing/candidates/upload", methods=["POST", "OPTIONS"])
def swing_candidates_upload():
    """swing_scanner.py posts today's candidates here."""
    global _swing_candidates_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        # Accept direct payload or signals-style {type, payload}
        if "type" in data and "payload" in data:
            data = data["payload"]
        count = len(data.get("candidates", []))
        # Verify the write actually landed on disk. Previously this returned
        # "ok" even when the volume was full, so the scanner thought it
        # succeeded while the dashboard kept serving the last saved scan.
        if not _save_json(SWING_CANDIDATES_FILE, data):
            return jsonify({"error": f"disk write failed: {_last_save_error}",
                            "candidates_received": count}), 507
        _swing_candidates_cache = data
        archived = _archive_candidates(data)
        return jsonify({"status": "ok", "candidates": count,
                        "archived": archived})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── GET /swing/us/candidates ─────────────────────────────────────
@app.route("/swing/us/candidates", methods=["GET", "OPTIONS"])
def swing_us_candidates_get():
    """Today's US swing trade candidates from swing_scanner_us.py
    (manual execution — recommendations only, no queue/order plumbing)."""
    global _swing_us_candidates_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    # Always read from disk — same 2-worker cache-coherence rule as the
    # India candidates endpoint.
    loaded = _load_json(SWING_US_CANDIDATES_FILE)
    if loaded:
        _swing_us_candidates_cache = loaded
    return jsonify(_sanitise(_swing_us_candidates_cache or {
        "candidates": [],
        "generated_at": None,
        "total_candidates": 0,
    }))


# ── POST /swing/us/candidates/upload ─────────────────────────────
@app.route("/swing/us/candidates/upload", methods=["POST", "OPTIONS"])
def swing_us_candidates_upload():
    """swing_scanner_us.py posts today's candidates here."""
    global _swing_us_candidates_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)
        if "type" in data and "payload" in data:
            data = data["payload"]
        count = len(data.get("candidates", []))
        if not _save_json(SWING_US_CANDIDATES_FILE, data):
            return jsonify({"error": f"disk write failed: {_last_save_error}",
                            "candidates_received": count}), 507
        _swing_us_candidates_cache = data
        return jsonify({"status": "ok", "candidates": count})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Swing scan lock ────────────────────────────────────────────────
# swing_scanner.py's cron runs on the Oracle VPS; the dashboard's manual
# trigger runs this same script on Railway. Two different machines, so a
# local lock file can't see across them — this API (the one thing both
# sides can always reach) is the shared lock both call into.
def _swing_scan_lock_age():
    """Seconds since the lock file was written, or None if no lock exists."""
    if not os.path.exists(SWING_SCAN_LOCK_FILE):
        return None
    return time.time() - os.path.getmtime(SWING_SCAN_LOCK_FILE)


def _claim_swing_scan_lock() -> bool:
    age = _swing_scan_lock_age()
    if age is not None and age < SWING_SCAN_TIMEOUT_SEC:
        return False
    os.makedirs(os.path.dirname(SWING_SCAN_LOCK_FILE), exist_ok=True)
    with open(SWING_SCAN_LOCK_FILE, "w") as f:
        f.write(str(time.time()))
    return True


def _release_swing_scan_lock():
    try:
        os.remove(SWING_SCAN_LOCK_FILE)
    except OSError:
        pass


@app.route("/swing/scan/claim", methods=["POST", "OPTIONS"])
def swing_scan_claim():
    """swing_scanner.py calls this at the start of run_scan(), wherever it's
    running (Oracle VPS cron or a Railway-triggered manual scan)."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    if _claim_swing_scan_lock():
        return jsonify({"ok": True})
    age = _swing_scan_lock_age()
    return jsonify({"ok": False, "started_seconds_ago": round(age or 0)}), 409


@app.route("/swing/scan/release", methods=["POST", "OPTIONS"])
def swing_scan_release():
    """swing_scanner.py calls this when run_scan() finishes (success or not)."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    _release_swing_scan_lock()
    return jsonify({"ok": True})


def _swing_scan_log_tail(n: int = 60) -> str:
    """Last n lines of the manual-scan log, for live display on the dashboard."""
    try:
        with open(SWING_SCAN_LOG_FILE, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except Exception:
        return ""


def _reap_swing_scan(proc):
    """Wait for the background scan, stamp a final marker in the log, free the
    lock (safety net in case the scanner was killed before it could release),
    and Telegram on failure. Success notification is sent by the scanner
    itself (the candidate summary)."""
    rc = proc.wait()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(SWING_SCAN_LOG_FILE, "a", encoding="utf-8") as f:
            if rc == 0:
                f.write(f"\n=== SCAN FINISHED OK · {stamp} ===\n")
            else:
                f.write(f"\n=== SCAN FAILED (exit {rc}) · {stamp} ===\n")
    except Exception:
        pass
    _release_swing_scan_lock()
    if rc != 0:
        _tg(f"❌ Manual swing scan failed (exit {rc}).\nCheck the dashboard scan log.")


def _try_heavy_lock():
    """Claim HEAVY_JOB_LOCK without waiting. Returns (fd, busy).

    fd is None when no lock is configured or when it is busy. A held fd
    is handed to the child process, so the lock lasts exactly as long as
    the scan does, with no release step that could be missed.
    """
    if not HEAVY_JOB_LOCK:
        return None, False
    import fcntl
    fd = os.open(HEAVY_JOB_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None, True
    return fd, False


@app.route("/swing/scan/trigger", methods=["POST", "OPTIONS"])
def swing_scan_trigger():
    """Kick off a swing_scanner.py run in the background. Non-blocking —
    returns immediately while the scan runs as a detached subprocess. The
    subprocess's output is streamed (unbuffered) to swing_scan.log so the
    dashboard can show live step-by-step progress; the lock itself is claimed
    by run_scan() once it starts, same as the Oracle VPS cron."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _enforce_upload_token()
    if auth_err:
        return auth_err

    age = _swing_scan_lock_age()
    if age is not None and age < SWING_SCAN_TIMEOUT_SEC:
        return jsonify({"status": "already_running", "started_seconds_ago": round(age)}), 409

    heavy_fd, busy = _try_heavy_lock()
    if busy:
        return jsonify({"status": "busy",
                        "error": "another heavy job (scanner or monthly screener) is "
                                 "running on the server — try again in a few minutes"}), 409

    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "swing_scanner.py")
    try:
        # Fresh log per run, with an immediate start marker so the dashboard
        # has something to show before the scanner prints its first line.
        log_f = open(SWING_SCAN_LOG_FILE, "w", encoding="utf-8")
        log_f.write(f"=== SCAN STARTED · {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
        log_f.write("Launching swing_scanner.py (this takes a few minutes)…\n")
        log_f.flush()
        env = {**os.environ, "SWING_SCAN_SOURCE": "manual", "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(
            [sys.executable, "-u", script_path],
            cwd=os.path.dirname(script_path),
            stdout=log_f,
            stderr=subprocess.STDOUT,   # merge tracebacks into the same log
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
            pass_fds=(heavy_fd,) if heavy_fd is not None else (),
        )
        threading.Thread(target=_reap_swing_scan, args=(proc,), daemon=True).start()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        # The child holds its own copy; closing ours leaves the lock with it.
        if heavy_fd is not None:
            os.close(heavy_fd)
    return jsonify({"status": "started"})


@app.route("/swing/scan/status", methods=["GET", "OPTIONS"])
def swing_scan_status():
    """Is a swing scan running, its live log tail, and when candidates last updated."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    age = _swing_scan_lock_age()
    running = age is not None and age < SWING_SCAN_TIMEOUT_SEC
    global _swing_candidates_cache
    loaded = _load_json(SWING_CANDIDATES_FILE)   # disk = source of truth
    if loaded:
        _swing_candidates_cache = loaded
    return jsonify({
        "running": running,
        "generated_at": (_swing_candidates_cache or {}).get("generated_at"),
        "log": _swing_scan_log_tail(),
    })


# ── GET /swing/live ──────────────────────────────────────────────
@app.route("/swing/live", methods=["GET", "OPTIONS"])
def swing_live_get():
    """Currently open swing positions (entered on Kite)."""
    global _swing_live_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    loaded = _load_json(SWING_LIVE_FILE)   # disk = source of truth (2 workers)
    _swing_live_cache = loaded if isinstance(loaded, list) else []
    return jsonify(_sanitise(_swing_live_cache))


# ── POST /swing/live/upload ──────────────────────────────────────
@app.route("/swing/live/upload", methods=["POST", "OPTIONS"])
def swing_live_upload():
    """
    Dashboard POSTs when user marks a swing trade as entered.
    Body: single trade record OR full list to replace.
    """
    global _swing_live_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)

        # Full list replace (e.g. [] to clear)
        if isinstance(data, list):
            _swing_live_cache = data
            _save_json(SWING_LIVE_FILE, _swing_live_cache)
            return jsonify({"status": "ok", "positions": len(_swing_live_cache)})

        # Single trade append
        if not data.get("ticker"):
            return jsonify({"error": "ticker required"}), 400
        if not _swing_live_cache:
            loaded = _load_json(SWING_LIVE_FILE)
            _swing_live_cache = loaded if isinstance(loaded, list) else []

        # Update if exists, else append
        existing_idx = next(
            (i for i, p in enumerate(_swing_live_cache)
             if p.get("ticker") == data["ticker"]), None
        )
        if existing_idx is not None:
            _swing_live_cache[existing_idx] = data
        else:
            _swing_live_cache.append(data)

        _save_json(SWING_LIVE_FILE, _swing_live_cache)
        return jsonify({"status": "ok", "positions": len(_swing_live_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── GET /swing/history ───────────────────────────────────────────
@app.route("/swing/history", methods=["GET", "OPTIONS"])
def swing_history_get():
    """All closed swing trades with P&L."""
    global _swing_history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    loaded = _load_json(SWING_HISTORY_FILE)   # disk = source of truth (2 workers)
    _swing_history_cache = loaded if isinstance(loaded, list) else []
    return jsonify({
        "trades":       _sanitise(_swing_history_cache),
        "total_trades": len(_swing_history_cache),
        "winners":      sum(1 for t in _swing_history_cache if t.get("realised_pnl_inr", 0) > 0),
        "total_pnl":    round(sum(t.get("realised_pnl_inr", 0) for t in _swing_history_cache), 2),
    })


# ── POST /swing/arm-exits ────────────────────────────────────────
@app.route("/swing/arm-exits", methods=["POST", "OPTIONS"])
def swing_arm_exits():
    """Place stop + T1 + T2 GTTs for a swing position, used by the manual
    "Enter Now" flow so protection doesn't depend on the fill postback.
    Verifies the buy actually filled first (via order_id) to avoid arming
    exits for an order still sitting unfilled."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        data     = request.get_json(force=True) or {}
        symbol   = (data.get("symbol") or "").strip().upper().replace(".NS", "")
        qty      = int(data.get("quantity") or 0)
        stop     = data.get("stop_loss")
        target1  = data.get("target1")
        target2  = data.get("target2")
        order_id = data.get("order_id")
        if not symbol or qty <= 0:
            return jsonify({"error": "symbol and quantity required"}), 400

        # Only arm once the buy has actually filled. Poll a few times —
        # an immediate market/through-live LIMIT fills in <2s, but Zerodha's
        # order status can still read OPEN for a moment right after placing.
        # A single check used to catch that OPEN and bail, so the fill went
        # through with no GTTs. Poll ~7s before giving up.
        fill_price = None
        o = None
        if order_id:
            for _attempt in range(5):
                orders, _ = _vps_get("/get-orders")
                olist = (orders or {}).get("orders") or []
                o = next((x for x in olist if str(x.get("order_id")) == str(order_id)), None)
                st = str((o or {}).get("status", "")).upper()
                if st == "COMPLETE":
                    break
                if st in ("REJECTED", "CANCELLED"):
                    return jsonify({"status": st.lower(),
                                    "message": f"order {st.lower()} — no exits armed"}), 200
                time.sleep(1.5)
            if o and str(o.get("status", "")).upper() != "COMPLETE":
                return jsonify({"status": "pending",
                                "message": "buy not filled yet — exits will arm on fill"}), 200
            # Capture the ACTUAL fill price so the position's cost basis is
            # real, not the scan-time price the dashboard stamped on entry.
            if o:
                try:
                    fp = float(o.get("average_price") or 0)
                    if fp > 0:
                        fill_price = fp
                except (TypeError, ValueError):
                    pass

        # Arm OCO protection: stop + target in ONE trigger per tranche,
        # so a fired leg auto-cancels its sibling (no orphaned triggers).
        _p = {"ticker": f"{symbol}.NS", "shares": qty, "stop_qty": qty,
              "stop_loss": stop, "target1": target1, "target2": target2,
              "current_price": fill_price, "buy_price": fill_price}
        _rep = _reconcile_position_gtts(_p, None)
        results = {"gtt_ids": _rep.get("gtt_ids") or [],
                   "stop_gtt_id": (_rep.get("gtt_ids") or [None])[0],
                   "placed": _rep.get("placed", [])}
        failures = [f"stop ₹{f['stop']} / target ₹{f.get('target')} × {f['qty']} — {f['error']}"
                    for f in _rep.get("failed", [])]

        ticker_ns = f"{symbol}.NS"
        live = list(_read_swing_live())
        idx = next((i for i, p in enumerate(live) if p.get("ticker") == ticker_ns), None)
        if idx is not None:
            upd = {"gtt_id": results.get("stop_gtt_id"),
                   "gtt_ids": results.get("gtt_ids"),
                   "stop_qty": qty}
            if fill_price:   # correct the cost basis to the real fill
                upd["buy_price"] = fill_price
                upd["price"] = fill_price
            live[idx].update(upd)
            _write_swing_live(live)
            if fill_price:
                results["fill_price"] = fill_price

        # Seed/refresh the QUEUE record for this position. SELL-fill
        # processing matches sells against queue entries with status
        # 'filled'; Enter-Now positions used to have no queue record at
        # all, so their exits were silently ignored — the position stayed
        # 'open' forever and leftover GTTs were never cancelled (the
        # NYKAA trailing-stop exit). The live-position fallback in
        # _process_swing_sell also covers this; the queue record makes
        # the position visible to every queue-based flow as well.
        try:
            pos = live[idx] if idx is not None else {}
            qrec = _read_queue()
            qe = qrec.get(ticker_ns) or {}
            qe.update({
                "ticker":     ticker_ns,
                "nse_symbol": symbol,
                "name":       pos.get("name", symbol),
                "status":     "filled",
                "quantity":   qty,
                "fill_qty":   qty,
                "fill_price": fill_price or pos.get("buy_price") or pos.get("price"),
                "fill_date":  time.strftime("%Y-%m-%d"),
                "stop_qty":   qty,
                "trail_high": fill_price or pos.get("buy_price") or 0,
                "stop_loss":  stop,
                "target1":    target1,
                "target2":    target2,
                "gtt_id":     results.get("stop_gtt_id"),
                "gtt_ids":    results.get("gtt_ids"),
                "order_id":   order_id,
                "source":     qe.get("source") or "enter_now",
                "trail_atr":  pos.get("trailing_stop") or qe.get("trail_atr"),
                # attribution snapshot from the live record
                "score":      pos.get("score"),
                "max_score":  pos.get("max_score", 100),
                "conviction": pos.get("conviction"),
                "sector":     pos.get("sector"),
                "sentiment_val":    pos.get("sentiment_val"),
                "sentiment_bucket": pos.get("sentiment_bucket"),
                "signals":    pos.get("signals"),
                "rr_ratio":   pos.get("rr_ratio"),
                "atr":        pos.get("atr"),
                "entry_type": pos.get("entry_type"),
                "regime":     pos.get("regime"),
            })
            qrec[ticker_ns] = qe
            _write_queue(qrec)
        except Exception as seed_err:
            print(f"⚠️  Could not seed queue record for {symbol}: {seed_err}")

        if failures:
            fail_lines = "\n".join(f"  • {f}" for f in failures)
            _tg(f"🚨 <b>{symbol}: exit GTT placement failed</b>\n{fail_lines}\n"
                f"⚠️ Place these manually on Kite.")
            return jsonify({"status": "partial", "failures": failures, **results}), 207
        _legs = " · ".join(
            f"₹{p['stop']:.0f}/₹{p['target']:.0f} × {p['qty']}sh"
            if p.get("target") else f"stop-only ₹{p['stop']:.0f} × {p['qty']}sh"
            for p in results.get("placed", [])) or "already armed"
        _tg(f"🛡 <b>{symbol}: OCO exits armed</b>\n{_legs}\n"
            f"Either leg firing cancels the other automatically.")
        return jsonify({"status": "ok", **results})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── GTT protection backstop ──────────────────────────────────────
def _cancel_gtt_id(gid):
    if not gid:
        return
    try:
        _vps_post("/cancel-gtt", {"gtt_id": gid})
        print(f"🗑 Cancelled GTT {gid}")
    except Exception as e:
        print(f"⚠️  GTT cancel failed ({gid}): {e}")


def _audit_protection(pos: dict, resting: list) -> list:
    """Check the invariants a protected position must satisfy, against what
    is ACTUALLY resting at the broker. Returns a list of violations.

    These are the properties that, when silently broken, cost real money:

      1. ONE stop level. Two tranches resting on different stops means the
         higher one fires first and sells on a pullback that never reached
         a target — exactly the premature sell that prompted this audit.
      2. Coverage EQUALS shares held. More than held → Zerodha rejects the
         sell at trigger time (an unprotected position that looks armed).
         Less than held → some shares have no stop at all.
      3. No stop at or above its own target — an inverted trigger that can
         never behave sensibly.

    Verification is against the broker's list, not our records, because a
    disagreement between the two is itself the failure being hunted."""
    ticker = str(pos.get("ticker") or "")
    symbol = ticker.replace(".NS", "").replace(".BO", "").upper()
    held = int(pos.get("stop_qty") or pos.get("shares")
               or pos.get("approx_shares") or 0)
    if held <= 0:
        return []

    mine = [g for g in (resting or [])
            if str(g.get("symbol", "")).upper() == symbol
            and str(g.get("status", "")).lower() == "active"
            and str(g.get("transaction_type", "")).upper() in ("SELL", "")]
    if not mine:
        return [f"{symbol}: {held} share(s) held with NO stop resting at the broker"]

    _targets = [float(pos[k]) for k in ("target1", "target2")
                if pos.get(k)]
    issues = []
    stops, coverage = [], 0
    for g in mine:
        trg = sorted(float(t) for t in (g.get("trigger_values") or []))
        if not trg:
            continue
        stops.append(round(trg[0], 2))
        # /get-gtts sums both legs of an OCO, so a two-leg trigger of N
        # per leg reports 2N — the STOP side covers half of that.
        total = int(g.get("quantity") or 0)
        coverage += (total // 2) if len(trg) == 2 else total
        # Kite always stores triggers ascending, so trg[0] IS the stop. The
        # meaningful check is whether that stop has drifted at or above one
        # of the position's own targets — the state that let one tranche
        # sit higher than the other and fire early.
        if _targets and trg[0] >= min(_targets):
            issues.append(f"{symbol}: GTT {g.get('gtt_id')} has its stop ₹{trg[0]} at or "
                          f"above the position's target ₹{min(_targets)} — it would sell "
                          f"before that target is reached")

    distinct = sorted(set(stops))
    if len(distinct) > 1:
        issues.append(
            f"{symbol}: {len(distinct)} DIFFERENT stop levels resting "
            f"({', '.join('₹%.2f' % s for s in distinct)}) — the highest fires "
            f"first and sells before any target is reached")
    if coverage > held:
        issues.append(f"{symbol}: stops cover {coverage} share(s) but only {held} held — "
                      f"Zerodha will REJECT the sell at trigger time, leaving it unprotected")
    elif coverage < held:
        issues.append(f"{symbol}: stops cover only {coverage} of {held} share(s) — "
                      f"{held - coverage} share(s) have no stop")
    return issues


def _reconcile_position_gtts(pos: dict, existing: list = None,
                             cancel_strays: bool = False) -> dict:
    """Bring one position's broker GTTs in line with _oco_plan(pos).

    Places any missing OCO, optionally cancels ones we recorded that the
    plan no longer wants (used after a partial exit, when the stop moves
    to break-even). Idempotent — an OCO that already covers a planned
    leg is left alone. Returns a report dict.

    `existing` is the broker's active GTT list for this symbol; pass None
    to skip broker verification (degraded mode) and rely on our own ids."""
    ticker = str(pos.get("ticker") or "")
    symbol = ticker.replace(".NS", "").replace(".BO", "").upper()
    plan   = _oco_plan(pos)
    rep    = {"ticker": ticker, "symbol": symbol, "planned": len(plan),
              "placed": [], "failed": [], "cancelled": [], "retired": []}
    if not plan:
        rep["protected"] = True   # nothing to protect (no qty or no stop)
        return rep

    last_px = (pos.get("current_price") or pos.get("price")
               or pos.get("buy_price"))
    known    = [g for g in (existing or []) if g]
    new_ids  = []
    kept_ids = []
    # Ids we have on record — gtt_ids is the current field, but positions
    # armed before OCO only carry the legacy singles.
    recorded = [g for g in (list(pos.get("gtt_ids") or [])
                            + [pos.get(k) for k in
                               ("gtt_id", "gtt_t1_id", "gtt_t2_id")]) if g]

    # ── Coverage guard: never ADD protection to a position that already
    # has enough, and trim any excess. ────────────────────────────────
    # Matching can fail for reasons that do NOT mean "unprotected" — a
    # level nudged by a trail, a quantity that changed, an id we lost
    # track of. Placing on every 30-minute sweep then STACKS duplicate
    # triggers. On 2026-09-15 BEL accumulated ~26 GTTs that way; when the
    # stop hit, all of them fired, the first sold the shares and every
    # other one was rejected for insufficient holdings — ~20 rejection
    # emails for a position that had already exited correctly.
    #
    # What decides whether more protection is needed is COVERAGE AT THE
    # BROKER, not whether the broker's triggers match our records.
    suppress_place = False
    covering_ids = []
    if existing is not None and plan:
        planned_qty = sum(q for _, _, q in plan)

        def _cov(g):
            # /get-gtts sums both legs, so a two-leg OCO of N per leg
            # reports 2N — its STOP side covers half of that.
            n = len(g.get("trigger_values") or [])
            t = int(g.get("quantity") or 0)
            return (t // 2) if n == 2 else t

        def _rank(g):
            # Keep triggers that match the plan; drop the strays first.
            for i, (s, t, q) in enumerate(plan):
                if t is not None and _gtt_matches(g, s, t, q):
                    return (0, i)
            return (1, 0)

        # Keep ONE trigger per plan tranche first, then top up with
        # unmatched ones only if still short. Filling by coverage alone
        # could keep two copies of the SAME tranche, which the retire
        # step below then cancels as a stale duplicate — leaving the
        # position under-covered.
        keep, covered = [], 0
        remaining = sorted(known, key=_rank)
        for _s, _t, _q in plan:
            if _t is None:
                continue
            m = next((g for g in remaining if _gtt_matches(g, _s, _t, _q)), None)
            if m is not None:
                keep.append(m)
                remaining.remove(m)
                covered += _cov(m)
        # Top-up must ignore STALE tranches — a two-leg trigger carrying a
        # target we planned but a stop we did not. The retire step below
        # cancels those, so counting them as coverage would suppress the
        # replacement and leave the position half-naked.
        _planned_tgts = {round(float(t), 2) for _, t, _ in plan if t}

        def _is_stale_tranche(g):
            trg = sorted(float(t) for t in (g.get("trigger_values") or []))
            return len(trg) == 2 and round(trg[1], 2) in _planned_tgts

        for g in list(remaining):
            if covered >= planned_qty:
                break
            if _is_stale_tranche(g):
                continue          # destined for retirement, not protection
            keep.append(g)
            remaining.remove(g)
            covered += _cov(g)
        excess = [g for g in remaining if g not in keep and not _is_stale_tranche(g)]
        # stale tranches stay in `known` so the retire step can cancel them
        known_stale = [g for g in remaining if _is_stale_tranche(g)]
        for g in excess:
            gid = g.get("gtt_id")
            _cancel_gtt_id(gid)
            rep["retired"].append({"gtt_id": gid,
                                   "trigger": (g.get("trigger_values") or [None])[0],
                                   "reason": "duplicate — position already fully covered"})
            print(f"♻️  Trimmed duplicate GTT {gid} for {symbol} — "
                  f"coverage already {covered}/{planned_qty}")
        known = keep + known_stale
        if covered >= planned_qty:
            suppress_place = True
            covering_ids = [g.get("gtt_id") for g in keep if g.get("gtt_id")]

    for stop, target, qty in plan:
        if target is None:
            # Stop-only tranche (no targets on the position): a single-leg
            # GTT is the correct shape, and an existing single-leg at that
            # level already covers it.
            match = next((g for g in known
                          if len(g.get("trigger_values") or []) == 1
                          and abs(float(g["trigger_values"][0]) - stop) / stop <= 0.005),
                         None)
            if match is not None and existing is not None:
                kept_ids.append(match.get("gtt_id"))
                known.remove(match)
                continue
            if existing is None and recorded and not cancel_strays:
                kept_ids.extend(recorded)
                break
            if suppress_place:
                continue      # already covered by a trigger we could not match
            if last_px and stop >= float(last_px):
                rep["failed"].append({
                    "stop": stop, "target": None, "qty": qty,
                    "error": f"stop ₹{stop} is at or above the last price "
                             f"₹{float(last_px):.2f} — already breached; exit "
                             f"rather than re-arming an instant trigger"})
                continue
            sgid, serr = _place_sell_gtt(symbol, stop, qty, last_px)
            if sgid:
                new_ids.append(sgid)
                rep["placed"].append({"gtt_id": sgid, "stop": stop,
                                      "target": None, "qty": qty})
                print(f"🛡 Stop-only GTT: {symbol} ₹{stop} × {qty} → {sgid}")
            else:
                rep["failed"].append({"stop": stop, "target": None,
                                      "qty": qty, "error": serr})
            continue
        match = next((g for g in known if _gtt_matches(g, stop, target, qty)), None)
        if match is not None and existing is not None:
            kept_ids.append(match.get("gtt_id"))
            known.remove(match)
            continue
        if existing is None and recorded and not cancel_strays:
            # Degraded: can't verify, but we recorded ids — trust them
            # rather than stacking duplicate triggers on the broker.
            # NOT when cancel_strays is set: that means the plan itself
            # changed (a partial exit moved the stop and halved the qty),
            # so the recorded ids are exactly what must be replaced.
            kept_ids.extend(recorded)
            break
        if suppress_place:
            continue          # already covered by a trigger we could not match
        gid, err = _place_oco_gtt(symbol, stop, target, qty, last_px)
        if gid:
            new_ids.append(gid)
            rep["placed"].append({"gtt_id": gid, "stop": stop,
                                  "target": target, "qty": qty})
            print(f"🛡 OCO placed: {symbol} stop ₹{stop} / target ₹{target} "
                  f"× {qty} → GTT {gid}")
            continue
        # A stop at or above the current price is not protection — it
        # fires the moment it is created. Re-creating one every sweep is
        # what turned an already-exited BEL position into ~20 rejection
        # emails. If the stop is breached the position needs EXITING, and
        # the alerter already says so; placing here would just re-sell
        # (or be rejected if the shares are gone).
        if last_px and stop >= float(last_px):
            rep["failed"].append({
                "stop": stop, "target": target, "qty": qty,
                "error": f"stop ₹{stop} is at or above the last price "
                         f"₹{float(last_px):.2f} — already breached; exit the "
                         f"position rather than re-arming a trigger that fires "
                         f"instantly"})
            continue
        # OCO impossible (price outside the band but stop still below it) —
        # a stop matters more than the target, so fall back to single-leg.
        sgid, serr = _place_sell_gtt(symbol, stop, qty, last_px)
        if sgid:
            new_ids.append(sgid)
            rep["placed"].append({"gtt_id": sgid, "stop": stop,
                                  "target": None, "qty": qty})
            print(f"🛡 Stop-only GTT: {symbol} ₹{stop} × {qty} → {sgid} "
                  f"(OCO not possible: {err})")
        else:
            rep["failed"].append({"stop": stop, "target": target,
                                  "qty": qty, "error": serr or err})

    if cancel_strays:
        planned_ids = set(str(i) for i in kept_ids + new_ids)
        # One id can appear in both gtt_ids and a legacy field — dedupe so
        # it isn't cancelled twice (the second call 404s and logs a
        # misleading "cancel failed").
        stale, seen = [], set()
        for gid in list(pos.get("gtt_ids") or []) + \
                   [pos.get(k) for k in ("gtt_id", "gtt_t1_id", "gtt_t2_id")]:
            if not gid or str(gid) in planned_ids or str(gid) in seen:
                continue
            seen.add(str(gid))
            stale.append(gid)
        for gid in stale:
            _cancel_gtt_id(gid)
            rep["cancelled"].append(gid)

    # ── Retire single-leg stops the OCO plan now supersedes ──────────
    # Once OCO coverage is resting, an older stop-only GTT at the same
    # level is DUPLICATE protection: if the stop hit, both would fire and
    # try to sell twice the shares held. Only runs when the OCO plan is
    # fully in place (nothing failed) and we can actually see the broker's
    # list — protection is never removed before its replacement exists.
    # Scope is deliberately narrow: a leftover single-leg is retired only
    # if we placed it (its id is on the position) or its trigger sits
    # within 0.5% of the planned stop, so a deliberately different manual
    # stop is left alone.
    if (existing is not None and not rep["failed"]
            and any(t is not None for _, t, _ in plan)):
        plan_stop = float(plan[0][0])
        # ── Retire STALE versions of our own tranches ────────────────
        # Guard first: retiring is only safe when something else is
        # already protecting the position. If nothing matched the plan
        # AND nothing was placed, every leftover here IS the protection —
        # cancelling it would leave the shares naked.
        if not (kept_ids or new_ids):
            known = []
        # A leftover two-leg trigger whose target is one WE planned is a
        # stale copy of that tranche (its stop or quantity no longer
        # matches, which is why it wasn't matched above). Leaving it
        # resting meant the position carried TWO different stops — and
        # the higher one fires first, selling while the real stop is
        # still far below. That is exactly how a position got sold on a
        # pullback that never touched T1.
        planned_targets = {round(float(t), 2) for _, t, _ in plan if t}
        for g in list(known):
            trg = sorted(float(t) for t in (g.get("trigger_values") or []))
            if len(trg) != 2:
                continue
            if round(trg[1], 2) in planned_targets:
                gid = g.get("gtt_id")
                _cancel_gtt_id(gid)
                rep["retired"].append({"gtt_id": gid, "trigger": trg[0],
                                       "reason": "stale tranche (conflicting stop)"})
                known.remove(g)
                print(f"♻️  Retired stale tranche {gid} for {symbol} "
                      f"(stop ₹{trg[0]} vs planned ₹{plan_stop}) — "
                      f"two different stops would have fired the higher one first")
        for g in list(known):
            trg = [float(t) for t in (g.get("trigger_values") or [])]
            if len(trg) != 1:
                continue                      # only single-leg triggers
            gid = g.get("gtt_id")
            same_level = plan_stop and abs(trg[0] - plan_stop) / plan_stop <= 0.005
            if str(gid) in {str(r) for r in recorded} or same_level:
                _cancel_gtt_id(gid)
                rep["retired"].append({"gtt_id": gid, "trigger": trg[0]})
                known.remove(g)
                print(f"♻️  Retired superseded single-leg stop {gid} "
                      f"(₹{trg[0]}) for {symbol} — OCO now covers it")

    ids = [i for i in (kept_ids + new_ids) if i]
    if suppress_place and not ids:
        ids = list(covering_ids)
        rep["covered_by_unmatched"] = True
    if ids:
        pos["gtt_ids"] = ids
        pos["gtt_id"]  = ids[0]          # legacy field / dashboard badge
    elif cancel_strays:
        pos["gtt_ids"] = []
        pos["gtt_id"]  = None
    if cancel_strays:
        pos.pop("gtt_t1_id", None)
        pos.pop("gtt_t2_id", None)
    rep["protected"] = bool(ids) and not rep["failed"]
    rep["gtt_ids"] = ids
    return rep



def _live_gtts_for(symbol: str) -> list:
    """Active SELL GTTs on Zerodha for one symbol. Verifying against the
    broker (not our stored gtt_id) is the point: an id can be stale after
    a trigger fires or a manual delete, and 'we stored an id' is not
    evidence that a stop is actually resting."""
    data, _ = _vps_get("/get-gtts")
    out = []
    for g in ((data or {}).get("gtts") or []):
        if str(g.get("symbol", "")).upper() != symbol.upper():
            continue
        if str(g.get("status", "")).lower() not in ("active", "", "triggered"):
            continue
        if str(g.get("status", "")).lower() == "triggered":
            continue
        out.append(g)
    return out


@app.route("/swing/ensure-gtts", methods=["POST", "OPTIONS"])
def swing_ensure_gtts():
    """Guarantee every open swing position has the OCO protection it
    should, verified against Zerodha's live GTT list.

    GTT placement can fail for reasons we only learn at the broker, and a
    failure used to leave a REAL position with no stop until someone read
    a Telegram message. This computes the desired OCO coverage for each
    position, places whatever is missing, then re-reads the broker's list
    to confirm the new triggers are genuinely resting. Idempotent — safe
    to run from the 30-min alerter cron and the dashboard button."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        gtt_data, gstatus = _vps_get("/get-gtts")
        broker_listed = isinstance(gtt_data, dict) and "gtts" in gtt_data
        degraded_note = None
        by_symbol = {}
        if broker_listed:
            for g in (gtt_data.get("gtts") or []):
                if str(g.get("status", "")).lower() != "active":
                    continue
                if str(g.get("transaction_type", "")).upper() not in ("SELL", ""):
                    continue
                by_symbol.setdefault(str(g.get("symbol", "")).upper(), []).append(g)
        else:
            # Can't verify against the broker (older executor without
            # /get-gtts, or the VPS is down). Doing NOTHING would leave a
            # real position with no stop — the failure this endpoint
            # exists to prevent — so fall back to our own recorded ids
            # and say plainly that verification was skipped.
            degraded_note = ((gtt_data or {}).get("error")
                             or f"could not list GTTs from the broker (HTTP {gstatus})")
            print(f"⚠️  ensure-gtts degraded: {degraded_note}")

        report, failures = [], []
        # Symbols whose SELL triggers have already FIRED. A held position
        # in this state means the exit happened and our records are stale
        # — re-arming it is exactly wrong. Because a fired trigger is no
        # longer "active" it drops out of by_symbol, so the sweep saw the
        # position as unprotected and placed a fresh pair every 30
        # minutes; each new pair fired instantly (price already through
        # the stop) and was rejected for insufficient holdings.
        triggered_syms = set()
        if broker_listed:
            for g in (gtt_data.get("gtts") or []):
                if str(g.get("status", "")).lower() == "triggered" and \
                        str(g.get("transaction_type", "")).upper() in ("SELL", ""):
                    triggered_syms.add(str(g.get("symbol", "")).upper())

        positions = list(_read_swing_live())
        changed = False

        for pos in positions:
            if not pos.get("ticker"):
                continue
            symbol = str(pos["ticker"]).replace(".NS", "").replace(".BO", "").upper()
            existing = by_symbol.get(symbol, []) if broker_listed else None
            if broker_listed and symbol in triggered_syms and not existing:
                msg = (f"{symbol} — its stop/target already TRIGGERED at Zerodha but "
                       f"the app still shows the position open. Not re-arming (that "
                       f"would stack triggers that fire instantly and get rejected). "
                       f"Record the exit with 'Mark Exited' or the T1/T2 buttons.")
                failures.append(msg)
                print(f"🚨 ensure-gtts: {msg}")
                report.append({"ticker": pos["ticker"], "symbol": symbol,
                               "planned": 0, "placed": [], "failed": [],
                               "cancelled": [], "retired": [],
                               "protected": True,   # exit fired; nothing to protect
                               "already_exited": True})
                continue
            before = list(pos.get("gtt_ids") or [])
            rep = _reconcile_position_gtts(pos, existing)
            if rep["placed"] or list(pos.get("gtt_ids") or []) != before:
                changed = True
            for f in rep["failed"]:
                failures.append(f"{symbol} stop ₹{f['stop']} × {f['qty']} — {f['error']}")
                print(f"🚨 ensure-gtts: {symbol} protection FAILED — {f['error']}")
            report.append(rep)

        if changed:
            _write_swing_live(positions)

        # ── Verify what we just placed actually EXISTS at the broker ──
        # "Placed OK" is only the API's word for it; a GTT id in a
        # response is not proof the trigger is resting.
        placed_ids = [str(p["gtt_id"]) for r in report for p in r["placed"]]
        resting = None
        if placed_ids and broker_listed:
            recheck, _ = _vps_get("/get-gtts")
            if isinstance(recheck, dict) and "gtts" in recheck:
                active = [g for g in (recheck.get("gtts") or [])
                          if str(g.get("status", "")).lower() == "active"]
                live_ids = {str(g.get("gtt_id")) for g in active}
                resting = [{"symbol": g.get("symbol"), "gtt_id": g.get("gtt_id"),
                            "trigger_values": g.get("trigger_values"),
                            "quantity": g.get("quantity")} for g in active]
                for r in report:
                    ghosts = [p for p in r["placed"]
                              if str(p["gtt_id"]) not in live_ids]
                    if ghosts:
                        r["protected"] = False
                        r["failed"].append({
                            "stop": ghosts[0]["stop"], "qty": ghosts[0]["qty"],
                            "error": f"GTT {ghosts[0]['gtt_id']} was accepted but is "
                                     f"NOT in Zerodha's active list — treat as unplaced",
                        })
                        failures.append(
                            f"{r['symbol']} — broker accepted GTT "
                            f"{ghosts[0]['gtt_id']} but it is not active on Zerodha")
                        print(f"🚨 ensure-gtts: {r['symbol']} GTT "
                              f"{ghosts[0]['gtt_id']} vanished after placement")

        # ── Invariant audit against what is REALLY resting ───────────
        # Reconciling is not the same as being correct: this re-reads the
        # broker and checks the properties that cost money when silently
        # broken (one stop level, coverage == held, no inverted trigger).
        audit = []
        if broker_listed:
            fresh, _ = _vps_get("/get-gtts")
            live_list = (fresh or {}).get("gtts") if isinstance(fresh, dict) else None
            if live_list is None:
                live_list = [g for gs in by_symbol.values() for g in gs]
            for pos in positions:
                audit += _audit_protection(pos, live_list)
        if audit:
            for a in audit:
                print(f"🚨 PROTECTION AUDIT: {a}")
            failures += audit

        unprotected = [r for r in report if not r["protected"]]
        placed_any = sum(len(r["placed"]) for r in report)
        if failures:
            _tg(("🚨 <b>Swing protection PROBLEM</b>\n" if audit else
                 "🚨 <b>Unprotected swing position(s)</b>\n")
                + "\n".join(f"  • {f}" for f in failures)
                + ("\n\n⚠️ Check Orders → GTT on Kite and fix these NOW — "
                   "the position is not protected the way the app thinks."
                   if audit else
                   "\n\n⚠️ Place these stop-losses manually on Kite NOW."))
        retired = [x for r in report for x in r.get("retired", [])]
        return jsonify({"status": "ok", "positions": len(report),
                        "audit": audit,
                        "gtts_placed": placed_any,
                        "gtts_retired": len(retired),
                        "retired": retired,
                        "unprotected": [r["symbol"] for r in unprotected],
                        "broker_verified": broker_listed,
                        "warning": degraded_note,
                        "resting_gtts": resting,
                        "report": report})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/swing/trail-stop", methods=["POST", "OPTIONS"])
def swing_trail_stop():
    """Ratchet a position's stop UP to a new trigger on Zerodha.

    Zerodha has no trailing GTT, so the trail is simulated: MODIFY each
    resting OCO in place, keeping its target leg and raising only the
    stop leg. Modifying keeps the same trigger id, so the position is
    never momentarily unprotected (delete-then-recreate has a window).
    Refuses to LOWER a stop — a trailing stop that can move down is worse
    than no trailing stop at all.

    Body: {ticker, new_stop, [last_price]}"""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        data     = request.get_json(force=True) or {}
        ticker   = str(data.get("ticker") or "").strip().upper()
        symbol   = ticker.replace(".NS", "").replace(".BO", "")
        try:
            new_stop = float(data.get("new_stop") or 0)
        except (TypeError, ValueError):
            new_stop = 0
        if not symbol or new_stop <= 0:
            return jsonify({"error": "ticker and new_stop required"}), 400

        positions = list(_read_swing_live())
        idx = next((i for i, p in enumerate(positions)
                    if str(p.get("ticker", "")).upper() in (ticker, f"{symbol}.NS")), None)
        if idx is None:
            return jsonify({"error": f"no open swing position for {symbol}"}), 404
        pos = positions[idx]
        qty = int(pos.get("stop_qty") or pos.get("shares") or 0)
        if qty <= 0:
            return jsonify({"error": "position has no quantity"}), 400

        current_stop = max(float(pos.get("tsl_stop") or 0),
                           float(pos.get("live_stop") or 0),
                           float(pos.get("stop_loss") or 0),
                           float(pos.get("stop_loss_price") or 0))
        if new_stop <= current_stop:
            return jsonify({"status": "unchanged",
                            "message": f"new stop ₹{new_stop} is not above the "
                                       f"current ₹{current_stop} — stops only ratchet up",
                            "current_stop": current_stop})

        last_px = (data.get("last_price") or pos.get("current_price")
                   or pos.get("price") or pos.get("buy_price"))
        if not last_px:
            quote, _ = _vps_get(f"/get-quote?symbol={_q(symbol)}")
            last_px = ((quote or {}).get(symbol) or {}).get("last_price")
        if not last_px:
            return jsonify({"error": "no last_price available"}), 502

        # Move the stop leg of every OCO resting for this symbol, keeping
        # each one's own target leg intact.
        gtt_data, _ = _vps_get("/get-gtts")
        mine = []
        if isinstance(gtt_data, dict) and "gtts" in gtt_data:
            mine = [g for g in (gtt_data.get("gtts") or [])
                    if str(g.get("symbol", "")).upper() == symbol.upper()
                    and str(g.get("status", "")).lower() == "active"]

        # Every tranche MUST end up on the same stop. Skipping one (because
        # the new stop sat above ITS target) left the position carrying two
        # different stops, and the higher one then fired on a pullback that
        # never reached any target. Clamp instead: keep the raise just below
        # the nearest target so it can be applied to every tranche.
        _targets = [sorted(float(t) for t in (g.get("trigger_values") or []))[-1]
                    for g in mine if len(g.get("trigger_values") or []) == 2]
        if _targets:
            _ceiling = round(min(_targets) - 0.05, 2)
            if new_stop >= _ceiling:
                print(f"↧ Trail for {symbol} clamped ₹{new_stop} → ₹{_ceiling} "
                      f"(must stay below the nearest target ₹{min(_targets)})")
                new_stop = _ceiling
                if new_stop <= current_stop:
                    return jsonify({"status": "unchanged",
                                    "message": f"stop is already at its ceiling just "
                                               f"below the nearest target ₹{min(_targets)}",
                                    "current_stop": current_stop})

        moved, errors = [], []
        for g in mine:
            trg = sorted(float(t) for t in (g.get("trigger_values") or []))
            if not trg:
                continue
            two_leg = len(trg) == 2
            target  = trg[-1] if two_leg else None
            if two_leg and new_stop >= target:
                errors.append(f"GTT {g.get('gtt_id')}: new stop ₹{new_stop} is at or "
                              f"above its target ₹{target} — left alone")
                continue
            leg_qty = max(1, int(g.get("quantity") or qty) // (2 if two_leg else 1))
            legs = [{"transaction_type": "SELL", "quantity": leg_qty,
                     "product": "CNC", "order_type": "LIMIT",
                     "price": round(new_stop * 0.995, 2)}]
            triggers = [new_stop]
            if two_leg:
                triggers.append(target)
                legs.append({"transaction_type": "SELL", "quantity": leg_qty,
                             "product": "CNC", "order_type": "LIMIT",
                             "price": round(target * 0.995, 2)})
            result, status = _vps_post("/modify-gtt", {
                "gtt_id": g.get("gtt_id"), "symbol": symbol,
                "trigger_type": "two-leg" if two_leg else "single",
                "trigger_values": triggers, "last_price": float(last_px),
                "orders": legs,
            })
            if (result or {}).get("error"):
                errors.append(f"GTT {g.get('gtt_id')}: {result['error']}")
            else:
                moved.append(g.get("gtt_id"))

        if not moved:
            # Nothing to modify (or all modifies failed) — place fresh
            # protection so the ratchet still happens.
            pos["tsl_stop"] = new_stop
            pos["stop_loss"] = new_stop
            pos["stop_loss_price"] = new_stop
            rep = _reconcile_position_gtts(pos, mine or None)
            if not rep["protected"]:
                return jsonify({"error": "could not move stop: "
                                         + "; ".join(errors or ["no GTT to modify"]),
                                "detail": rep}), 502
            positions[idx] = pos
            _write_swing_live(positions)
            _ids = rep.get("gtt_ids") or []
            return jsonify({"status": "ok", "action": "replaced",
                            "gtt_ids": _ids,
                            "gtt_id": _ids[0] if _ids else None,
                            "old_stop": current_stop, "new_stop": new_stop,
                            "errors": errors})

        pos["tsl_stop"]        = new_stop
        pos["stop_loss"]       = new_stop
        pos["stop_loss_price"] = new_stop
        pos["gtt_ids"]         = moved
        pos["gtt_id"]          = moved[0]
        pos["stop_qty"]        = qty
        pos["trail_high"]      = max(float(pos.get("trail_high") or 0), float(last_px))
        positions[idx] = pos
        _write_swing_live(positions)

        q = _read_queue()
        for k in (f"{symbol}.NS", symbol):
            if k in q:
                q[k].update({"tsl_stop": new_stop, "live_stop": new_stop,
                             "gtt_id": moved[0], "trail_high": pos["trail_high"]})
                _write_queue(q)
                break

        print(f"📈 Trail stop modified: {symbol} ₹{current_stop} → ₹{new_stop} "
              f"on GTT(s) {moved}")
        return jsonify({"status": "ok", "action": "modified", "gtt_ids": moved,
                        "gtt_id": moved[0], "old_stop": current_stop,
                        "new_stop": new_stop, "errors": errors})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── POST /swing/reconcile-sells ──────────────────────────────────
@app.route("/swing/reconcile-sells", methods=["POST", "OPTIONS"])
def swing_reconcile_sells():
    """Polling backstop for missed SELL postbacks (GTT stop/target exits).
    Scans today's Zerodha order book for COMPLETE SELLs on tickers we
    hold (queue 'filled' entries + /swing/live positions) and processes
    any that never made it into history. Deduped by order_id, so calling
    it repeatedly is safe. Called by the swing alerter's 30-min cron and
    the 2 PM cancel run — sells only stay invisible until the next pass,
    instead of forever when a postback is missed."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        orders, ostatus = _vps_get("/get-orders")
        # _vps_get returns (data, STATUS) — `ostatus` is 200 on success, so
        # testing it for truthiness reported an empty order book as
        # "could not fetch orders: 200" and made Sync exits fail on any day
        # with no matching orders. Only a real transport/broker error counts.
        if not isinstance(orders, dict) or (orders.get("error") and ostatus != 200):
            return jsonify({"error": f"could not fetch orders: "
                                     f"{(orders or {}).get('error', ostatus)}"}), 502
        olist = orders.get("orders")
        if olist is None:
            olist = orders.get("result") if isinstance(orders.get("result"), list) else []

        q = _read_queue()
        watched = {k.replace(".NS", "").replace(".BO", "") for k, v in q.items()
                   if v.get("status") == "filled"}
        for p in _read_swing_live():
            t = str(p.get("ticker") or "")
            if t:
                watched.add(t.replace(".NS", "").replace(".BO", ""))

        processed, already = [], 0
        for o in olist:
            osym = str(o.get("tradingsymbol", "")).upper()
            if (str(o.get("status", "")).upper() != "COMPLETE"
                    or str(o.get("transaction_type", "")).upper() != "SELL"
                    or osym not in watched):
                continue
            oid = str(o.get("order_id", ""))
            if _swing_history_has_order(oid):
                already += 1
                continue
            try:
                fp = float(o.get("average_price") or 0)
                fq = int(o.get("filled_quantity") or o.get("quantity") or 0)
            except (TypeError, ValueError):
                continue
            if fp > 0 and fq > 0:
                outcome = _process_swing_sell(osym, oid, fp, fq)
                # duplicate_exit / no_position are NOT new records —
                # counting them as processed made the dashboard's Sync
                # alert claim it "recorded" an exit that was skipped.
                if str(outcome).startswith("processed:"):
                    processed.append({"symbol": osym, "order_id": oid,
                                      "outcome": outcome})
                else:
                    already += 1
                print(f"🔄 Sell reconcile: {osym} #{oid} → {outcome}")
        return jsonify({"status": "ok", "processed": processed,
                        "already_recorded": already,
                        "watched": sorted(watched)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── POST /swing/record-exit ──────────────────────────────────────
@app.route("/swing/record-exit", methods=["POST", "OPTIONS"])
def swing_record_exit():
    """Manually record a swing exit that happened on Zerodha (a GTT fired
    or a hand-placed sell) but never reached the app — the dashboard's
    quick 'T1 hit' / 'T2 hit' buttons call this. Thin wrapper over
    _process_swing_sell, so the bookkeeping is IDENTICAL to the automated
    postback path: history record with the exit reason classified from
    the price (near T1 → TARGET1, etc.) + R-multiple, GTT housekeeping
    (cancel leftovers on full close, break-even stop re-placed after T1),
    live-position and queue sync, and the Telegram summary."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        data   = request.get_json(force=True) or {}
        ticker = str(data.get("ticker") or "").strip().upper()
        symbol = ticker.replace(".NS", "").replace(".BO", "")
        try:
            price = float(data.get("sell_price") or 0)
            qty   = int(data.get("qty") or 0)
        except (TypeError, ValueError):
            price, qty = 0, 0
        if not symbol or price <= 0 or qty <= 0:
            return jsonify({"error": "ticker, sell_price and qty required"}), 400
        # Millisecond id — a per-second id made two records for the same
        # symbol in the same second collide with the order-id dedupe.
        order_id = f"MANUAL-{symbol}-{int(time.time() * 1000)}"
        outcome = _process_swing_sell(symbol, order_id, price, qty)
        if outcome == "no_position":
            return jsonify({"error": f"no open swing position found for {symbol}"}), 404
        if outcome == "duplicate_exit":
            return jsonify({"status": "duplicate",
                            "message": f"An exit for {symbol} with the same "
                                       f"date, quantity and price is already "
                                       f"recorded — nothing added."})
        return jsonify({"status": "ok", "outcome": outcome, "order_id": order_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── POST /swing/history/remove ───────────────────────────────────
# Path contains "/remove" so the before_request token gate protects it.
@app.route("/swing/history/remove", methods=["POST", "OPTIONS"])
def swing_history_remove():
    """Delete closed-trade record(s) matching ticker (+ optional exit_date /
    sell_price). Used to scrub bad/phantom entries. Does NOT touch Zerodha."""
    global _swing_history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True) or {}
        ticker = data.get("ticker")
        if not ticker:
            return jsonify({"error": "ticker required"}), 400
        exit_date  = data.get("exit_date")
        sell_price = data.get("sell_price")
        if not _swing_history_cache:
            loaded = _load_json(SWING_HISTORY_FILE)
            _swing_history_cache = loaded if isinstance(loaded, list) else []

        def _matches(t):
            if t.get("ticker") != ticker:
                return False
            if exit_date and t.get("exit_date") != exit_date:
                return False
            if sell_price not in (None, "") and \
                    round(float(t.get("sell_price") or 0), 2) != round(float(sell_price), 2):
                return False
            return True

        before = len(_swing_history_cache)
        _swing_history_cache = [t for t in _swing_history_cache if not _matches(t)]
        removed = before - len(_swing_history_cache)
        _save_json(SWING_HISTORY_FILE, _swing_history_cache)
        return jsonify({"ok": True, "removed": removed, "total": len(_swing_history_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── POST /swing/history/upload ───────────────────────────────────
@app.route("/swing/history/upload", methods=["POST", "OPTIONS"])
def swing_history_upload():
    """
    Dashboard POSTs a closed swing trade here.
    Body: single trade record to append, OR [] to clear.
    """
    global _swing_history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        data = request.get_json(force=True)

        # Clear/replace with list
        if isinstance(data, list):
            _swing_history_cache = data
            _save_json(SWING_HISTORY_FILE, _swing_history_cache)
            return jsonify({"ok": True, "total": len(_swing_history_cache), "action": "replaced"})

        if not data.get("ticker"):
            return jsonify({"error": "ticker required"}), 400
        if not _swing_history_cache:
            loaded = _load_json(SWING_HISTORY_FILE)
            _swing_history_cache = loaded if isinstance(loaded, list) else []

        if _is_duplicate_close(_swing_history_cache, data):
            return jsonify({"ok": True, "duplicate": True,
                            "total": len(_swing_history_cache),
                            "note": "already recorded — not appended"})

        _swing_history_cache.append(data)
        _swing_history_cache.sort(
            key=lambda r: r.get("exit_date", ""), reverse=True
        )
        _save_json(SWING_HISTORY_FILE, _swing_history_cache)
        return jsonify({"ok": True, "total": len(_swing_history_cache)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Closed-trade duplicate report / cleanup ─────────────────────
@app.route("/history/duplicates", methods=["GET", "POST", "OPTIONS"])
def history_duplicates():
    """Find — and optionally remove — closed trades recorded twice.

    The history endpoints appended without a duplicate check until now,
    so a double-tap on Mark Exited or a retried request wrote the same
    sale twice. Every statistic built on that book is then wrong: trade
    count, win rate, average return, and the attribution analysis.

    GET, or POST without apply=true, only reports. Removal keeps the
    FIRST record of each group and drops the rest, so the surviving copy
    is the one originally written.

    ?book=swing (default) | india | us
    """
    global _swing_history_cache, _history_cache, _us_history_cache
    if request.method == "OPTIONS":
        return jsonify({}), 200

    book = (request.args.get("book") or "swing").lower()
    books = {
        "swing": (SWING_HISTORY_FILE, "_swing_history_cache"),
        "india": (HISTORY_FILE, "_history_cache"),
        "us":    (US_HISTORY_FILE, "_us_history_cache"),
    }
    if book not in books:
        return jsonify({"error": f"book must be one of {sorted(books)}"}), 400
    path, cache_name = books[book]

    records = _load_json(path)
    records = records if isinstance(records, list) else []

    keep, groups = [], []
    for rec in records:
        if _is_duplicate_close(keep, rec):
            for g in groups:
                if _close_key(g["kept"]) == _close_key(rec):
                    g["extra"] += 1
                    break
            continue
        keep.append(rec)
        groups.append({"kept": rec, "extra": 0})

    dupes = [{
        "ticker":     g["kept"].get("ticker"),
        "exit_date":  g["kept"].get("exit_date") or g["kept"].get("sell_date"),
        "sell_price": g["kept"].get("sell_price"),
        "copies":     g["extra"] + 1,
    } for g in groups if g["extra"]]

    payload = {
        "book": book,
        "total": len(records),
        "unique": len(keep),
        "duplicates": sum(d["copies"] - 1 for d in dupes),
        "groups": dupes,
    }

    apply_it = request.method == "POST" and \
        (request.get_json(force=True, silent=True) or {}).get("apply") is True
    if not apply_it:
        payload["applied"] = False
        payload["note"] = ("report only — POST {\"apply\": true} to remove "
                           "the extra copies")
        return jsonify(payload)

    _save_json(path, keep)
    globals()[cache_name] = keep
    payload["applied"] = True
    payload["note"] = f"removed {payload['duplicates']} duplicate record(s)"
    return jsonify(payload)


# ── SWING QUEUE — automated 9AM entry ───────────────────────────

_swing_queue: dict = {}  # keyed by ticker, e.g. "RELIANCE.NS"


def _read_queue() -> dict:
    global _swing_queue
    data = _load_json(SWING_QUEUE_FILE)
    _swing_queue = data if isinstance(data, dict) else {}
    return _swing_queue


def _write_queue(q: dict):
    global _swing_queue
    _swing_queue = q
    _save_json(SWING_QUEUE_FILE, q)


@app.route("/swing/queue", methods=["GET", "OPTIONS"])
def swing_queue_get():
    """Return current queue. Optional ?status= filter."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    q = _read_queue()
    status_filter = request.args.get("status", "")
    if status_filter:
        q = {k: v for k, v in q.items() if v.get("status") == status_filter}
    return jsonify({"queue": list(q.values()), "count": len(q)})


@app.route("/swing/queue", methods=["POST"])
def swing_queue_add():
    """Add or replace a ticker in the queue."""
    try:
        entry = request.get_json(force=True) or {}
        ticker = entry.get("ticker")
        if not ticker:
            return jsonify({"error": "ticker required"}), 400
        from datetime import datetime as _dt
        q = _read_queue()
        entry.setdefault("queued_at", _dt.now().isoformat())
        entry.setdefault("status", "queued")
        q[ticker] = entry
        _write_queue(q)
        print(f"✅ Swing queue: added {ticker} (qty={entry.get('quantity')})")
        return jsonify({"status": "ok", "ticker": ticker, "count": len(q)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/swing/queue/remove", methods=["POST", "OPTIONS"])
def swing_queue_remove():
    """Remove a ticker from the queue."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        ticker = (request.get_json(force=True) or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "ticker required"}), 400
        q = _read_queue()
        removed = ticker in q
        q.pop(ticker, None)
        _write_queue(q)
        print(f"✅ Swing queue: removed {ticker}")
        return jsonify({"status": "ok", "removed": removed, "count": len(q)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/swing/queue/update", methods=["POST", "OPTIONS"])
def swing_queue_update():
    """Patch one or more queue entries. Body: [{ticker, ...fields}] or {ticker, ...fields}."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        payload = request.get_json(force=True)
        updates = payload if isinstance(payload, list) else [payload]
        q = _read_queue()
        for upd in updates:
            ticker = upd.get("ticker")
            if ticker and ticker in q:
                q[ticker].update({k: v for k, v in upd.items() if k != "ticker"})
                print(f"✅ Swing queue: updated {ticker} → {upd.get('status', '?')}")
        _write_queue(q)
        return jsonify({"status": "ok", "updated": len(updates)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── GET /swing/prices ────────────────────────────────────────────
@app.route("/swing/prices", methods=["GET", "OPTIONS"])
def swing_prices():
    """
    Live prices for all open swing positions.
    Same pattern as /prices but reads from swing/live.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        global _swing_live_cache
        if not _swing_live_cache:
            loaded = _load_json(SWING_LIVE_FILE)
            _swing_live_cache = loaded if isinstance(loaded, list) else []

        if not _swing_live_cache:
            return jsonify({"prices": {}})

        import yfinance as yf
        import math

        tickers = list({p["ticker"] for p in _swing_live_cache if p.get("ticker")})
        prices  = {}

        for ticker in tickers:
            try:
                fi = yf.Ticker(ticker).fast_info
                price = getattr(fi, "last_price", None) or getattr(fi, "regular_market_price", None)
                prev  = getattr(fi, "previous_close", None)
                chg   = getattr(fi, "regular_market_change_percent", None)
                if price and not math.isnan(float(price)):
                    p = float(price)
                    # Calculate change_pct from previous_close if fast_info chg is 0/None
                    if (not chg or math.isnan(float(chg)) or float(chg) == 0) and prev:
                        chg = (p - float(prev)) / float(prev) * 100
                    prices[ticker] = {
                        "price":      round(p, 2),
                        "change_pct": round(float(chg) if chg and not math.isnan(float(chg)) else 0, 2),
                    }
            except Exception:
                pass

        return jsonify({"prices": _sanitise(prices)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/swing/queue/prices", methods=["GET", "OPTIONS"])
def swing_queue_prices():
    """Live prices for pending queue tickers (status queued/order_placed),
    so the dashboard can show a current price next to the target entry."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        q = _read_queue()
        tickers = list({v["ticker"] for v in q.values()
                        if v.get("ticker") and v.get("status") in ("queued", "order_placed")})
        if not tickers:
            return jsonify({"prices": {}})

        import yfinance as yf
        import math
        prices = {}
        for ticker in tickers:
            try:
                fi = yf.Ticker(ticker).fast_info
                price = getattr(fi, "last_price", None) or getattr(fi, "regular_market_price", None)
                prev  = getattr(fi, "previous_close", None)
                chg   = getattr(fi, "regular_market_change_percent", None)
                if price and not math.isnan(float(price)):
                    p = float(price)
                    if (not chg or math.isnan(float(chg)) or float(chg) == 0) and prev:
                        chg = (p - float(prev)) / float(prev) * 100
                    prices[ticker] = {
                        "price":      round(p, 2),
                        "change_pct": round(float(chg) if chg and not math.isnan(float(chg)) else 0, 2),
                    }
            except Exception:
                pass
        return jsonify({"prices": _sanitise(prices)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500




# ════════════════════════════════════════════════════════════════
#  KITE CONNECT WEBHOOK ENDPOINTS
#  These URLs are registered in Zerodha Kite Connect app settings:
#    Redirect URL: https://<railway-domain>/kite/callback
#    Postback URL: https://<railway-domain>/kite/postback
# ════════════════════════════════════════════════════════════════

ORACLE_VPS_URL   = os.getenv("ORACLE_VPS_URL", "")   # e.g. http://80.225.201.62:5001
EXECUTOR_SECRET  = os.getenv("EXECUTOR_SECRET", "")   # shared secret with Oracle VPS
_TG_BOT          = os.getenv("TELEGRAM_BOT_TOKEN", "")
_TG_CHAT         = os.getenv("TELEGRAM_CHAT_ID", "")

_VPS_HEADERS = lambda: {"X-Executor-Secret": EXECUTOR_SECRET}


def _tg(msg: str):
    if not _TG_BOT or not _TG_CHAT:
        return
    try:
        import urllib.request as _ur, json as _j
        body = _j.dumps({"chat_id": _TG_CHAT, "text": msg, "parse_mode": "HTML"}).encode()
        req = _ur.Request(f"https://api.telegram.org/bot{_TG_BOT}/sendMessage",
                          data=body, headers={"Content-Type": "application/json"}, method="POST")
        with _ur.urlopen(req, timeout=10):
            pass
    except Exception as e:
        print(f"Telegram error: {e}")


def _vps_parse(raw: bytes, status: int, endpoint: str) -> dict:
    """Parse a VPS response body that is USUALLY but not always JSON.

    Flask serves an HTML page for 404/500, so json.loads() on an error
    body raised JSONDecodeError from inside the except-handler — which
    escaped the helper entirely and surfaced to the user as the useless
    'Expecting value: line 1 column 1 (char 0)'. That is exactly what a
    call to an endpoint the executor doesn't have yet looks like, so the
    message must name the real problem instead."""
    import json as _json
    text = ""
    try:
        text = (raw or b"").decode("utf-8", "replace").strip()
        parsed = _json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        return {"result": parsed}
    except Exception:
        pass
    if status == 404:
        return {"error": f"the trading server has no {endpoint} endpoint "
                         f"(HTTP 404) — update and restart kite_executor on "
                         f"the VPS: git pull && sudo systemctl restart kite-executor"}
    snippet = " ".join(text.split())[:160] or "<empty response>"
    return {"error": f"trading server returned a non-JSON response "
                     f"(HTTP {status}) for {endpoint}: {snippet}"}


def _vps_post(endpoint: str, payload: dict):
    import urllib.request, urllib.error, json as _json
    if not ORACLE_VPS_URL:
        return {"error": "Oracle VPS not configured"}, 503
    body = _json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{ORACLE_VPS_URL}{endpoint}", data=body,
        headers={"Content-Type": "application/json", **_VPS_HEADERS()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _vps_parse(resp.read(), resp.status, endpoint), resp.status
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        return _vps_parse(raw, e.code, endpoint), e.code
    except Exception as e:
        return {"error": str(e)}, 502


def _vps_get(endpoint: str):
    import urllib.request, urllib.error, json as _json
    if not ORACLE_VPS_URL:
        return {"error": "Oracle VPS not configured"}, 503
    req = urllib.request.Request(
        f"{ORACLE_VPS_URL}{endpoint}",
        headers=_VPS_HEADERS(),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return _vps_parse(resp.read(), resp.status, endpoint), resp.status
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        return _vps_parse(raw, e.code, endpoint), e.code
    except Exception as e:
        return {"error": str(e)}, 502


@app.route("/kite/quote", methods=["GET", "OPTIONS"])
def kite_quote():
    """Proxy live LTP from Zerodha. ?symbol=RELIANCE or ?symbol=RELIANCE,TCS"""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return jsonify({"error": "symbol required"}), 400
    result, status = _vps_get(f"/get-quote?symbol={_q(symbol)}")
    return jsonify(result), status


@app.route("/kite/historical", methods=["GET", "OPTIONS"])
def kite_historical():
    """Proxy daily OHLCV from Zerodha. ?symbol=RELIANCE&days=400"""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    symbol = request.args.get("symbol", "").strip().upper()
    days   = request.args.get("days", "400")
    if not symbol:
        return jsonify({"error": "symbol required"}), 400
    result, status = _vps_get(f"/get-historical?symbol={_q(symbol)}&days={days}")
    return jsonify(result), status


@app.route("/kite/place-order", methods=["POST", "OPTIONS"])
def kite_place_order():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    data = request.get_json(force=True) or {}

    # Zerodha's API rejects bare MARKET orders ("market protection" required).
    # Convert to a LIMIT order priced 0.5% through the live Zerodha LTP so it
    # fills immediately like a market order. Done here (server-side) so it
    # works regardless of frontend cache or the VPS executor's code version.
    order_type = (data.get("order_type") or "MARKET").upper()
    if order_type == "MARKET" and not data.get("price"):
        symbol = (data.get("symbol") or "").strip().upper()
        side   = (data.get("side") or "BUY").upper()
        if symbol:
            q, qstatus = _vps_get(f"/get-quote?symbol={_q(symbol)}")
            ltp = (q or {}).get(symbol, {}).get("last_price")
            if ltp:
                buffer    = 1.005 if side == "BUY" else 0.995
                raw_price = float(ltp) * buffer
                # NSE tick size is ₹0.05 — round to nearest 0.05
                data["price"]      = round(round(raw_price / 0.05) * 0.05, 2)
                data["order_type"] = "LIMIT"

    result, status = _vps_post("/place-order", data)
    return jsonify(result), status


@app.route("/kite/cancel-order", methods=["POST", "OPTIONS"])
def kite_cancel_order():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    data = request.get_json(force=True) or {}
    result, status = _vps_post("/cancel-order", data)
    return jsonify(result), status


@app.route("/kite/get-pnl", methods=["GET", "OPTIONS"])
def kite_get_pnl():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    result, status = _vps_get("/get-pnl")
    return jsonify(result), status


# Live broker connectivity: a real quote proves both the VPS is reachable
# AND the Zerodha token is valid (the VPS /health only checks a token file
# exists, not that it still works). Cached 60s so dashboard polling doesn't
# hammer Zerodha.
_broker_status = {"ts": 0.0, "data": None}


@app.route("/kite/broker-status", methods=["GET", "OPTIONS"])
def kite_broker_status():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    now = time.time()
    if _broker_status["data"] and now - _broker_status["ts"] < 60:
        return jsonify(_broker_status["data"])

    result, status = _vps_get("/get-quote?symbol=RELIANCE")
    data = {"checked_at": time.strftime("%H:%M:%S")}
    px = None
    if isinstance(result, dict):
        px = (result.get("RELIANCE") or {}).get("last_price")

    if status == 200 and px:
        data.update({"connected": True, "reason": "Live quote OK", "last_price": px})
        # A reachable-but-STALE executor is the nastiest failure mode: quotes
        # work, so everything looks connected, while newer endpoints 404 and
        # fixes that live in the executor silently never run. Surface it.
        health, hstatus = _vps_get("/health")
        missing = []
        if isinstance(health, dict) and hstatus == 200:
            routes = health.get("routes")
            if routes is None:
                missing = ["/health has no route list — pre-2026.07.31 build"]
            else:
                missing = [r for r in ("/get-gtts", "/modify-gtt") if r not in routes]
            data["executor_version"] = health.get("version")
        if missing:
            data["stale_executor"] = True
            data["reason"] = ("Trading server is running OLD code — "
                              "git pull && sudo systemctl restart kite-executor")
            print(f"⚠️  Stale executor detected: missing {missing}")
    else:
        err = ""
        if isinstance(result, dict):
            err = str(result.get("error", "")).lower()
        if any(k in err for k in ("token", "api_key", "invalid", "forbidden", "expired")) \
                or status in (401, 403):
            reason = "Token expired — re-login to Kite"
        elif status in (0, 502, 503) or "not configured" in err \
                or "refused" in err or "timed out" in err or "unreachable" in err:
            reason = "VPS unreachable"
        else:
            reason = (result.get("error") if isinstance(result, dict) else None) \
                or f"No live quote (HTTP {status})"
        data.update({"connected": False, "reason": reason})

    _broker_status.update({"ts": now, "data": data})
    return jsonify(data)


@app.route("/kite/callback", methods=["GET", "OPTIONS"])
def kite_callback():
    """
    Zerodha redirects here after OAuth login with ?request_token=xxx&status=success.
    Forwards the request_token to the Oracle VPS to exchange for an access_token.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200

    status        = request.args.get("status", "")
    request_token = request.args.get("request_token", "")
    message       = request.args.get("message", "")

    if status != "success" or not request_token:
        print(f"⚠️  Kite callback error: status={status} message={message}")
        return f"""
        <html><body style="font-family:sans-serif;padding:40px">
        <h2>Kite Login Failed</h2>
        <p>Status: {status}</p>
        <p>Message: {message or 'Unknown error'}</p>
        </body></html>
        """, 400

    print(f"✅ Kite callback: request_token={request_token[:8]}… status={status}")

    # Forward to Oracle VPS to exchange for access_token
    exchange_ok = False
    if ORACLE_VPS_URL:
        try:
            import urllib.request, urllib.error
            import json as _json
            payload = _json.dumps({"request_token": request_token}).encode()
            req = urllib.request.Request(
                f"{ORACLE_VPS_URL}/exchange-token",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Executor-Secret": EXECUTOR_SECRET,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = _json.loads(resp.read())
                exchange_ok = result.get("status") == "ok"
                print(f"✅ Token exchanged for user: {result.get('user_id')}")
        except Exception as e:
            print(f"⚠️  Could not forward token to Oracle VPS: {e}")

    status_msg = "Access token updated on trading server." if exchange_ok else (
        "Token received. Trading server update skipped (VPS not configured)."
        if not ORACLE_VPS_URL else
        "Warning: token received but trading server exchange failed — check VPS logs."
    )

    return f"""
    <html><body style="font-family:sans-serif;padding:40px;max-width:500px;margin:auto">
    <h2>&#10003; Kite Login Successful</h2>
    <p>{status_msg}</p>
    <p style="color:#888;font-size:13px">You can close this window.</p>
    </body></html>
    """


# ── Postback helpers: GTT placement + swing live/history sync ─────

def _place_sell_gtt(symbol: str, trigger_price, qty: int, last_price=None):
    """Place a single-leg SELL GTT via the VPS in /place-gtt's actual
    contract: {symbol, trigger_values, last_price, orders}. Kite GTT legs
    must be LIMIT orders — price the limit 0.5% through the trigger
    (tick-rounded) so it fills like a market order once triggered.
    Returns (gtt_id | None, error | None)."""
    try:
        trigger = round(float(trigger_price), 2)
        if not last_price:
            quote, _ = _vps_get(f"/get-quote?symbol={_q(symbol)}")
            last_price = ((quote or {}).get(symbol) or {}).get("last_price")
        if not last_price:
            return None, "no last_price available for GTT"
        limit_price = round(round(trigger * 0.995 / 0.05) * 0.05, 2)
        result, status = _vps_post("/place-gtt", {
            "symbol":         symbol,
            "trigger_values": [trigger],
            "last_price":     float(last_price),
            "orders": [{
                "transaction_type": "SELL",
                "quantity":         int(qty),
                "product":          "CNC",
                "order_type":       "LIMIT",
                "price":            limit_price,
            }],
        })
        gtt_id = _norm_gtt_id((result or {}).get("gtt_id"))
        if gtt_id:
            return gtt_id, None
        return None, (result or {}).get("error", f"HTTP {status}")
    except Exception as e:
        return None, str(e)


def _norm_gtt_id(raw):
    """Unwrap a GTT id that arrives as {"trigger_id": …}.

    The Kite SDK returns a dict from place_gtt/modify_gtt. Storing that
    dict as the trigger id meant verifying it against Zerodha's list of
    plain integer ids never matched, so a correctly placed GTT was
    reported as a ghost ("accepted but not active"). Normalised at the
    executor now, but kept here too so an older executor can't poison
    the stored ids."""
    if isinstance(raw, dict):
        for k in ("trigger_id", "gtt_id", "id"):
            if raw.get(k) is not None:
                return raw[k]
        return None
    return raw


def _place_oco_gtt(symbol: str, stop, target, qty: int, last_price=None):
    """Place a two-leg OCO GTT: stop-loss AND target in ONE trigger.

    Zerodha cancels the other leg automatically when either fires, which
    is the whole point — the old design placed separate stop / T1 / T2
    GTTs, so a fired target left a stale stop (and vice versa) that had
    to be cleaned up by hand. Kite requires stop < LTP < target for a
    two-leg trigger; callers fall back to a single-leg stop when that
    doesn't hold. Returns (gtt_id | None, error | None)."""
    try:
        stop   = round(float(stop), 2)
        target = round(float(target), 2)
        qty    = int(qty)
        if qty <= 0:
            return None, "quantity must be > 0"
        if not last_price:
            quote, _ = _vps_get(f"/get-quote?symbol={_q(symbol)}")
            last_price = ((quote or {}).get(symbol) or {}).get("last_price")
        if not last_price:
            return None, "no last_price available for GTT"
        lp = float(last_price)
        if not (stop < lp < target):
            return None, (f"OCO needs stop < LTP < target "
                          f"(stop ₹{stop}, LTP ₹{lp}, target ₹{target})")
        legs = [
            # Both legs priced 0.5% through their trigger so they fill
            # like market orders once triggered.
            {"transaction_type": "SELL", "quantity": qty, "product": "CNC",
             "order_type": "LIMIT", "price": round(stop * 0.995, 2)},
            {"transaction_type": "SELL", "quantity": qty, "product": "CNC",
             "order_type": "LIMIT", "price": round(target * 0.995, 2)},
        ]
        result, status = _vps_post("/place-gtt", {
            "symbol":         symbol,
            "trigger_type":   "two-leg",
            "trigger_values": [stop, target],
            "last_price":     lp,
            "orders":         legs,
        })
        gtt_id = _norm_gtt_id((result or {}).get("gtt_id"))
        if gtt_id:
            return gtt_id, None
        return None, (result or {}).get("error", f"HTTP {status}")
    except Exception as e:
        return None, str(e)


def _oco_plan(pos: dict) -> list:
    """The OCO coverage an open position SHOULD have, as
    [(stop, target, qty), …].

    Declarative on purpose: every path (fill, arm, ensure, partial exit)
    computes this and reconciles to it, instead of patching individual
    GTTs incrementally — which is how stale and orphaned triggers kept
    appearing. Scale-out is expressed as two OCOs sharing one stop:
    half exits at T1, half at T2, and the stop covers both halves."""
    qty = int(pos.get("stop_qty") or pos.get("shares")
              or pos.get("approx_shares") or pos.get("fill_qty")
              or pos.get("quantity") or 0)
    stop = (pos.get("tsl_stop") or pos.get("live_stop")
            or pos.get("stop_loss") or pos.get("stop_loss_price"))
    if not stop and pos.get("trail_atr"):
        # Monthly holds carry an ATR trailing distance rather than a fixed
        # stop level — derive the level from the high-water mark.
        base = (pos.get("trail_high") or pos.get("fill_price")
                or pos.get("buy_price") or pos.get("price"))
        if base:
            try:
                stop = round(float(base) - float(pos["trail_atr"]), 2)
            except (TypeError, ValueError):
                stop = None
    if qty <= 0 or not stop:
        return []
    stop = float(stop)
    t1 = pos.get("target1")
    t2 = pos.get("target2")
    t1 = float(t1) if t1 else None
    t2 = float(t2) if t2 else None
    if not t1 and not t2:
        # No targets recorded — the stop still MUST rest. Returning an
        # empty plan here would have reported the position "protected"
        # while placing nothing at all.
        return [(stop, None, qty)]
    # A stop at or above a tranche's own target is nonsensical — the
    # target should have taken that exit. Pair the stop only with targets
    # still ABOVE it; a tranche whose target the stop has passed becomes
    # stop-only, so an inverted OCO can never be created.
    if t1 and stop >= t1:
        t1 = None
    if t2 and stop >= t2:
        t2 = None
    if not t1 and not t2:
        return [(stop, None, qty)]
    # After T1 is booked the remainder runs to T2 behind the (break-even)
    # stop; a single share can't be halved, so it books at the first target.
    if pos.get("target1_booked"):
        tgt = t2 or t1
        return [(stop, tgt, qty)] if tgt else []
    if qty == 1:
        tgt = t1 or t2
        return [(stop, tgt, 1)] if tgt else []
    q1 = qty // 2
    q2 = qty - q1
    plan = []
    if q1 > 0 and t1:
        plan.append((stop, t1, q1))
    if q2 > 0:
        tgt = t2 or t1
        if tgt:
            plan.append((stop, tgt, q2))
    return plan


def _gtt_matches(g: dict, stop: float, target: float, qty: int) -> bool:
    """Does a broker GTT already provide this exact OCO coverage?
    Triggers within 0.5% and the same per-leg quantity."""
    trg = [float(t) for t in (g.get("trigger_values") or [])]
    if len(trg) != 2:
        return False
    want = (float(stop), float(target))
    for got, exp in zip(sorted(trg), sorted(want)):
        if not exp or abs(got - exp) / exp > 0.005:
            return False
    # /get-gtts sums the legs, so a 2-leg OCO of N reports 2N
    gq = int(g.get("quantity") or 0)
    return gq in (int(qty), int(qty) * 2)


def _read_swing_live() -> list:
    global _swing_live_cache
    if not _swing_live_cache:
        loaded = _load_json(SWING_LIVE_FILE)
        _swing_live_cache = loaded if isinstance(loaded, list) else []
    return _swing_live_cache


def _write_swing_live(positions: list):
    global _swing_live_cache
    _swing_live_cache = positions
    _save_json(SWING_LIVE_FILE, positions)


def _append_swing_history(rec: dict):
    global _swing_history_cache
    if not _swing_history_cache:
        loaded = _load_json(SWING_HISTORY_FILE)
        _swing_history_cache = loaded if isinstance(loaded, list) else []
    _swing_history_cache.append(rec)
    _swing_history_cache.sort(key=lambda r: r.get("exit_date", ""), reverse=True)
    _save_json(SWING_HISTORY_FILE, _swing_history_cache)


def _swing_history_has_order(order_id: str) -> bool:
    """Dedupe guard — Zerodha can redeliver a postback for the same fill."""
    global _swing_history_cache
    if not _swing_history_cache:
        loaded = _load_json(SWING_HISTORY_FILE)
        _swing_history_cache = loaded if isinstance(loaded, list) else []
    return any(str(t.get("order_id", "")) == str(order_id)
               for t in _swing_history_cache)


def _classify_swing_exit(fill_price: float, stop_loss, target1, target2) -> str:
    """Label a SELL fill by proximity to the known exit levels. The old
    quantity-equality test was ambiguous for even lots (qty_t1 == qty_t2).
    Falls back to MANUAL_EXIT when the fill is >2% from every level."""
    levels = {"STOP_LOSS": stop_loss, "TARGET1": target1, "TARGET2": target2}
    valid = {k: float(v) for k, v in levels.items() if v}
    if not valid or not fill_price:
        return "MANUAL_EXIT"
    closest = min(valid, key=lambda k: abs(fill_price - valid[k]))
    if abs(fill_price - valid[closest]) / valid[closest] <= 0.02:
        return closest
    return "MANUAL_EXIT"


def _has_equivalent_manual_exit(ticker_ns: str, order_id: str,
                                fill_price: float, fill_qty: int,
                                exit_date: str) -> bool:
    """Substance-level dedupe. A hand-recorded exit (Mark Exited / the
    T1-T2 buttons) and the same real-world sale arriving via postback or
    reconcile carry DIFFERENT order ids (none / MANUAL-… vs Zerodha's),
    so the order-id dedupe cannot link them — recording one then syncing
    produced a duplicate closed trade. Treat two records as the same
    sale when ticker, exit date and share count match and the sell price
    is within 2% — but only when at least one side is manual, so two
    genuine same-day Zerodha tranches (distinct real ids) are never
    suppressed."""
    global _swing_history_cache
    if not _swing_history_cache:
        loaded = _load_json(SWING_HISTORY_FILE)
        _swing_history_cache = loaded if isinstance(loaded, list) else []
    incoming_manual = str(order_id or "").startswith("MANUAL-")
    for t in _swing_history_cache:
        if t.get("ticker") != ticker_ns or str(t.get("exit_date")) != exit_date:
            continue
        if int(t.get("shares") or 0) != int(fill_qty):
            continue
        existing_id = str(t.get("order_id") or "")
        existing_manual = (not existing_id) or existing_id.startswith("MANUAL-")
        if not (incoming_manual or existing_manual):
            continue
        try:
            sp = float(t.get("sell_price") or 0)
        except (TypeError, ValueError):
            continue
        if sp > 0 and fill_price > 0 and abs(sp - fill_price) / sp <= 0.02:
            return True
    return False


def _process_swing_sell(symbol: str, order_id: str,
                        fill_price: float, fill_qty: int) -> str:
    """Process a COMPLETE swing SELL fill: classify the exit, append the
    closed-trade record, cancel/replace leftover GTTs, sync the queue and
    /swing/live, and Telegram the outcome. Called from the Zerodha
    postback AND the /swing/reconcile-sells polling backstop (deduped by
    order_id, so processing the same fill twice is a no-op).

    Position lookup: the swing QUEUE ('filled' entry) first; if the
    ticker was entered via the dashboard's Enter-Now flow it may exist
    only in /swing/live — fall back to that record. (NYKAA's trailing
    stop fired and the sale was silently ignored because this handler
    used to require a queue entry that Enter-Now never created: the
    position stayed 'open' forever and its leftover GTTs were never
    cancelled.) Returns an outcome string for logs/reconcile reports."""
    symbol    = (symbol or "").upper().replace(".NS", "").replace(".BO", "")
    ticker_ns = f"{symbol}.NS"

    if _swing_history_has_order(order_id):
        return "already_recorded"
    if _has_equivalent_manual_exit(ticker_ns, order_id, fill_price, fill_qty,
                                   time.strftime("%Y-%m-%d")):
        print(f"⏭ {symbol}: an equivalent exit is already recorded today "
              f"(manual/auto pair) — skipping duplicate")
        return "duplicate_exit"

    q     = _read_queue()
    entry = q.get(ticker_ns) or q.get(symbol)
    t_key = ticker_ns if ticker_ns in q else (symbol if symbol in q else None)
    if entry and entry.get("status") != "filled":
        entry, t_key = None, None

    if not entry:
        pos = next((p for p in _read_swing_live()
                    if p.get("ticker") in (ticker_ns, symbol)), None)
        if not pos:
            return "no_position"
        entry = {
            "status":     "filled",
            "fill_qty":   pos.get("shares"),
            "quantity":   pos.get("shares"),
            "stop_qty":   pos.get("stop_qty") or pos.get("shares"),
            "stop_loss":  pos.get("stop_loss") or pos.get("stop_loss_price"),
            "live_stop":  pos.get("live_stop"),
            "target1":    pos.get("target1"),
            "target2":    pos.get("target2"),
            "gtt_id":     pos.get("gtt_id"),
            "gtt_t1_id":  pos.get("gtt_t1_id"),
            "gtt_t2_id":  pos.get("gtt_t2_id"),
            "name":       pos.get("name", symbol),
            "fill_price": pos.get("buy_price") or pos.get("price"),
            "fill_date":  pos.get("entry_date") or pos.get("buy_date"),
            "score":      pos.get("score"),
            "max_score":  pos.get("max_score", 100),
            "conviction": pos.get("conviction"),
            "sector":     pos.get("sector"),
            "sentiment_val":    pos.get("sentiment_val"),
            "sentiment_bucket": pos.get("sentiment_bucket"),
            "signals":    pos.get("signals"),
            "rr_ratio":   pos.get("rr_ratio"),
            "atr":        pos.get("atr"),
            "entry_type": pos.get("entry_type"),
            "regime":     pos.get("regime"),
        }

    bought_qty = int(entry.get("fill_qty") or entry.get("quantity") or 0)
    stop_loss  = entry.get("stop_loss")
    target1    = entry.get("target1")
    target2    = entry.get("target2")
    gtt_id     = entry.get("gtt_id")
    gtt_t1_id  = entry.get("gtt_t1_id")
    gtt_t2_id  = entry.get("gtt_t2_id")
    name       = entry.get("name", symbol)
    buy_price  = float(entry.get("fill_price") or 0)

    def _cancel_gtt(gid):
        if gid:
            try:
                _vps_post("/cancel-gtt", {"gtt_id": gid})
                print(f"🗑 Cancelled GTT {gid}")
            except Exception as ce:
                print(f"⚠️  GTT cancel failed ({gid}): {ce}")

    # Classify by fill-price proximity, not quantity equality
    # (even lots made qty_t1 == qty_t2 ambiguous). After T1
    # the working stop is live_stop (break-even), not the
    # planned stop — classify against where the GTT actually
    # sits or a break-even stop fill would read MANUAL_EXIT.
    exit_reason = _classify_swing_exit(
        fill_price, entry.get("live_stop") or stop_loss,
        target1, target2)

    remaining_before = int(entry.get("stop_qty") or bought_qty)
    sold             = min(fill_qty, remaining_before)
    remaining_after  = remaining_before - sold
    closed           = remaining_after <= 0

    # ── History record (real exit reason, deduped by order) ──
    # Carries the entry-time signal snapshot so closed trades
    # can be attributed back to what the scanner saw, plus
    # the R-multiple (pnl per unit of planned risk).
    today_str = time.strftime("%Y-%m-%d")
    risk = (buy_price - float(stop_loss)) \
        if buy_price and stop_loss and float(stop_loss) < buy_price else None
    _append_swing_history({
        "ticker":            ticker_ns,
        "name":              name,
        "buy_price":         buy_price,
        "sell_price":        fill_price,
        "shares":            sold,
        "entry_date":        entry.get("fill_date")
                             or str(entry.get("placed_at", ""))[:10],
        "exit_date":         today_str,
        "realised_pnl_inr":  round((fill_price - buy_price) * sold, 2),
        "realised_pnl_pct":  round((fill_price - buy_price) / buy_price * 100, 2)
                             if buy_price else 0,
        "exit_reason":       exit_reason,
        "order_id":          order_id,
        "auto":              True,
        # entry-time snapshot (attribution)
        "score":             entry.get("score"),
        "max_score":         entry.get("max_score", 100),
        "conviction":        entry.get("conviction"),
        "sector":            entry.get("sector"),
        "sentiment_val":     entry.get("sentiment_val"),
        "sentiment_bucket":  entry.get("sentiment_bucket"),
        "signals":           entry.get("signals"),
        "rr_ratio":          entry.get("rr_ratio"),
        "atr":               entry.get("atr"),
        "entry_type":        entry.get("entry_type"),
        "regime":            entry.get("regime"),
        "planned_stop":      stop_loss,
        "planned_t1":        target1,
        "planned_t2":        target2,
        "r_multiple":        round((fill_price - buy_price) / risk, 2)
                             if risk else None,
    })

    # ── GTT housekeeping (declarative) ───────────────────
    # Previously this patched individual GTTs by hand — cancel this id,
    # re-place that one — which is how stale and orphaned triggers kept
    # appearing. Now: update the position to its post-exit state and
    # reconcile the broker to the OCO plan that state implies.
    live_positions = list(_read_swing_live())
    idx = next((i for i, p in enumerate(live_positions)
                if p.get("ticker") in (ticker_ns, symbol)), None)

    # Collect every trigger id we know of, from BOTH the queue entry and
    # the live position. ensure-gtts writes the authoritative gtt_ids
    # list onto the POSITION; reading only the queue entry lost the
    # second OCO of a scale-out pair, which then survived the exit as an
    # orphan (it would try to sell shares already gone).
    all_ids = []
    for src in (entry, live_positions[idx] if idx is not None else {}):
        for gid in (src.get("gtt_ids") or []):
            if gid and gid not in all_ids:
                all_ids.append(gid)
        for legacy in ("gtt_id", "gtt_t1_id", "gtt_t2_id"):
            gid = src.get(legacy)
            if gid and gid not in all_ids:
                all_ids.append(gid)

    new_stop, reconcile_rep = None, None
    if closed:
        # Whole position gone — cancel every trigger still standing.
        # A fired OCO leg auto-cancels its sibling leg, but the OTHER
        # OCO (the second tranche) is independent and must go.
        for gid in all_ids:
            _cancel_gtt_id(gid)
        if t_key:
            q[t_key].update({
                "status":    "closed",
                "stop_qty":  0,
                "exit_date": today_str,
                "gtt_id":    None,
                "gtt_ids":   [],
                "gtt_t1_id": None,
                "gtt_t2_id": None,
            })
            _write_queue(q)
        if idx is not None:
            live_positions.pop(idx)
            _write_swing_live(live_positions)
    else:
        # Partial exit. After T1 the stop moves to BREAK-EVEN — the
        # remaining tranche can no longer turn a winner into a loser.
        new_stop = float(stop_loss) if stop_loss else None
        if exit_reason == "TARGET1" and buy_price:
            new_stop = max(new_stop or 0, round(buy_price, 2))

        if idx is not None:
            p = live_positions[idx]
            p["shares"]   = remaining_after
            p["stop_qty"] = remaining_after
            p["gtt_ids"]  = all_ids
            if exit_reason == "TARGET1":
                p["target1_booked"] = True   # stops the alerter re-alerting
            if new_stop:
                p["stop_loss"] = p["stop_loss_price"] = p["live_stop"] = new_stop
            p["current_price"] = fill_price
            p["gtt_ids"] = all_ids
            # Reconcile against what the broker ACTUALLY still holds — the
            # fired OCO is already gone from that list, so it is never
            # "cancelled" redundantly. cancel_strays=True clears the
            # pre-exit OCOs that no longer match the (smaller,
            # higher-stopped) plan.
            _bro, _ = _vps_get("/get-gtts")
            _sym_gtts = None
            if isinstance(_bro, dict) and "gtts" in _bro:
                _sym_gtts = [g for g in (_bro.get("gtts") or [])
                             if str(g.get("symbol", "")).upper() == symbol.upper()
                             and str(g.get("status", "")).lower() == "active"]
            reconcile_rep = _reconcile_position_gtts(p, _sym_gtts, cancel_strays=True)
            live_positions[idx] = p
            _write_swing_live(live_positions)

        if t_key:
            q[t_key].update({
                "stop_qty":  remaining_after,
                "gtt_ids":   (reconcile_rep or {}).get("gtt_ids") or [],
                "gtt_id":    ((reconcile_rep or {}).get("gtt_ids") or [None])[0],
                "live_stop": new_stop,
                "gtt_t1_id": None,
                "gtt_t2_id": None,
            })
            _write_queue(q)

    # ── Telegram ─────────────────────────────────────────
    pnl = round((fill_price - buy_price) * sold, 2)
    pnl_txt = f"{'🟢 +' if pnl >= 0 else '🔴 −'}₹{abs(pnl):,.0f}"
    label = {"TARGET1": "🎯 T1 hit", "TARGET2": "🎯 T2 hit",
             "STOP_LOSS": "🛑 Stop hit",
             "MANUAL_EXIT": "👤 Manual sell"}[exit_reason]
    if closed:
        _tg(
            f"{label}: <b>{name} ({symbol})</b>\n"
            f"Sold {sold} shares @ ₹{fill_price:.2f} — {pnl_txt}\n"
            f"Position fully closed 🏁 (logged as {exit_reason})\n"
            f"🤖 Remaining GTTs cancelled, records updated."
        )
    else:
        stop_desc = (f"₹{new_stop} (break-even)"
                     if exit_reason == "TARGET1" and new_stop == round(buy_price, 2)
                     else f"₹{new_stop}")
        _rr = reconcile_rep or {}
        sl_note = (f"OCO re-armed for {remaining_after}sh — stop {stop_desc} ✅"
                   if _rr.get("protected") else
                   f"⚠️ Re-arming FAILED ("
                   + "; ".join(str(f.get("error")) for f in _rr.get("failed", []))
                   + f") — manually set a stop for {remaining_after}sh at {stop_desc}")
        _tg(
            f"{label}: <b>{name} ({symbol})</b>\n"
            f"Sold {sold} of {remaining_before} shares @ "
            f"₹{fill_price:.2f} — {pnl_txt}\n"
            f"{remaining_after} shares still held.\n"
            f"🤖 {sl_note}"
        )
    print(f"📨 Swing exit processed: {symbol} {exit_reason} "
          f"sold={sold} remaining={remaining_after}")
    return f"processed:{exit_reason}"


@app.route("/kite/postback", methods=["POST", "OPTIONS"])
def kite_postback():
    """
    Zerodha POSTs order status updates here (fills, rejections, cancellations).
    On a BUY fill for a queued swing trade: auto-place GTT stop-loss.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200

    try:
        # Zerodha POSTs a JSON body, but the parse used to rely on
        # get_json(silent=True), which returns None unless the Content-Type is
        # exactly application/json. Kite's postbacks arrived with a different
        # (or missing) Content-Type, so every field fell back to its "?"
        # default and `status == "COMPLETE"` never matched → fills were never
        # processed. Force-parse the body regardless of Content-Type, then
        # fall back to raw-body JSON and finally form-encoded.
        data = request.get_json(force=True, silent=True)
        if not data and request.data:
            try:
                data = json.loads(request.data.decode("utf-8"))
            except Exception:
                data = None
        if not data:
            data = request.form.to_dict()
        if not isinstance(data, dict):
            data = {}

        if not data:
            print(f"⚠️  Postback with unparseable body — "
                  f"Content-Type={request.content_type!r} "
                  f"raw={request.data[:200]!r}")

        # Verify Zerodha's checksum, but FAIL OPEN: a mismatch (e.g. a
        # timestamp-format quirk in the checksum formula) must not silently
        # drop fills and skip GTT placement. Log it and process anyway,
        # unless KITE_POSTBACK_STRICT is explicitly set.
        if not _verify_postback_checksum(data):
            if os.getenv("KITE_POSTBACK_STRICT", "").lower() in ("1", "true", "yes"):
                print(f"🚫 Postback REJECTED — bad checksum (order_id="
                      f"{data.get('order_id', '?')}) [strict mode]")
                return jsonify({"error": "invalid checksum"}), 403
            print(f"⚠️  Postback checksum mismatch (order_id="
                  f"{data.get('order_id', '?')}) — processing anyway "
                  f"(set KITE_POSTBACK_STRICT=1 to reject).")

        order_id  = str(data.get("order_id", "?"))
        status    = data.get("status", "?")
        symbol    = data.get("tradingsymbol", "?")
        side      = data.get("transaction_type", "?")
        qty       = data.get("quantity", "?")
        avg_price = data.get("average_price", "?")

        print(f"📬 Kite postback: {side} {qty}x{symbol} @ ₹{avg_price} "
              f"→ {status} (order_id={order_id})")

        # Auto GTT stop-loss when a queued swing BUY fills
        if status == "COMPLETE" and side == "BUY" and avg_price:
            try:
                fill_price = float(avg_price)
                fill_qty   = int(data.get("filled_quantity") or qty or 0)
            except (TypeError, ValueError):
                fill_price, fill_qty = 0, 0

            if fill_price > 0 and fill_qty > 0:
                # ── Swing queue: auto-place GTT stop-loss ──────────────
                q = _read_queue()
                ticker_ns = f"{symbol}.NS"
                entry = q.get(ticker_ns) or q.get(symbol)
                t_key = ticker_ns if ticker_ns in q else (symbol if symbol in q else None)

                if entry and entry.get("status") in ("queued", "order_placed"):
                    stop_loss = entry.get("stop_loss")
                    target1   = entry.get("target1")
                    target2   = entry.get("target2")
                    qty_t1    = fill_qty // 2
                    qty_t2    = fill_qty - qty_t1

                    # ── Arm OCO protection (stop + target in ONE
                    # trigger, so a fired leg auto-cancels its sibling) ──
                    _p = {"ticker": ticker_ns, "shares": fill_qty,
                          "stop_qty": fill_qty, "stop_loss": stop_loss,
                          "target1": target1, "target2": target2,
                          "current_price": fill_price, "price": fill_price,
                          "buy_price": fill_price}
                    _rep = _reconcile_position_gtts(_p, None)
                    gtt_ids = _rep.get("gtt_ids") or []
                    gtt_id = gtt_ids[0] if gtt_ids else None
                    gtt_failures = [
                        f"stop ₹{f['stop']} / target ₹{f.get('target')} "
                        f"× {f['qty']}sh — {f['error']}"
                        for f in _rep.get("failed", [])
                    ]

                    # A silent GTT failure means an unprotected position —
                    # that exact failure mode went unnoticed for months.
                    # Fail LOUDLY so the user can place the orders manually.
                    if gtt_failures:
                        fail_lines = "\n".join(f"  • {f}" for f in gtt_failures)
                        print(f"🚨 GTT placement failed for {symbol}:\n{fail_lines}")
                        _tg(
                            f"🚨 <b>{symbol}: GTT placement FAILED after fill</b>\n"
                            f"Bought {fill_qty} @ ₹{fill_price:.2f} — these exit "
                            f"orders could NOT be placed:\n{fail_lines}\n\n"
                            f"⚠️ Place them manually on Kite NOW — the position "
                            f"is unprotected until you do."
                        )
                    else:
                        legs = " · ".join(
                            f"₹{p['stop']:.0f}/₹{p['target']:.0f} × {p['qty']}sh"
                            if p.get("target") else
                            f"stop-only ₹{p['stop']:.0f} × {p['qty']}sh"
                            for p in _rep.get("placed", []))
                        _tg(
                            f"✅ <b>{symbol}: swing entry filled</b>\n"
                            f"Bought {fill_qty} @ ₹{fill_price:.2f}\n"
                            f"🛡 OCO armed (stop/target): {legs}\n"
                            f"Either leg firing cancels the other automatically."
                        )

                    if t_key:
                        q[t_key].update({
                            "status":     "filled",
                            "fill_price": fill_price,
                            "fill_qty":   fill_qty,
                            "fill_date":  time.strftime("%Y-%m-%d"),
                            "stop_qty":   fill_qty,
                            "trail_high": fill_price,
                            "order_id":   order_id,
                            "gtt_id":     gtt_id,
                            "gtt_ids":    gtt_ids,
                        })
                        _write_queue(q)

                    # Sync the fill into /swing/live so the alerter and the
                    # dashboard see it without manual double-entry. Same
                    # record shape the dashboard's Enter modal uses.
                    live_positions = list(_read_swing_live())
                    today_str = time.strftime("%Y-%m-%d")
                    pos = {
                        "ticker":          ticker_ns,
                        "name":            entry.get("name", symbol),
                        "buy_price":       fill_price,
                        "price":           fill_price,
                        "stop_loss":       stop_loss,
                        "stop_loss_price": stop_loss,
                        "stop_pct":        entry.get("stop_pct"),
                        "target1":         target1,
                        "target2":         target2,
                        "trailing_stop":   entry.get("trail_atr"),
                        "rr_ratio":        entry.get("rr_ratio"),
                        "conviction":      entry.get("conviction"),
                        "score":           entry.get("score"),
                        "max_score":       entry.get("max_score", 100),
                        "atr":             entry.get("atr"),
                        "sector":          entry.get("sector"),
                        "sentiment_val":   entry.get("sentiment_val"),
                        "sentiment_bucket": entry.get("sentiment_bucket"),
                        "entry_type":      entry.get("entry_type"),
                        "rsi":             entry.get("rsi"),
                        "vol_ratio":       entry.get("vol_ratio"),
                        "regime":          entry.get("regime"),
                        "entry_date":      today_str,
                        "buy_date":        today_str,
                        "shares":          fill_qty,
                        "signals":         entry.get("signals"),
                        "order_id":        order_id,
                        "source":          "auto_fill",
                    }
                    idx = next((i for i, p in enumerate(live_positions)
                                if p.get("ticker") == ticker_ns), None)
                    if idx is not None:
                        live_positions[idx] = pos
                    else:
                        live_positions.append(pos)
                    _write_swing_live(live_positions)
                    print(f"✅ Swing live position synced: {ticker_ns} {fill_qty}sh")

                elif not entry:
                    # Backstop for "Enter Now" fills: no queue entry, but if a
                    # /swing/live position exists for this symbol WITHOUT exit
                    # GTTs (e.g. arm-exits ran before the fill registered), arm
                    # them now from the fill notification.
                    live_positions = list(_read_swing_live())
                    lp = next((p for p in live_positions
                               if p.get("ticker") in (ticker_ns, symbol)), None)
                    if lp and not lp.get("gtt_id"):
                        lp["shares"]        = lp.get("shares") or fill_qty
                        lp["stop_qty"]      = fill_qty
                        lp["current_price"] = fill_price
                        rep = _reconcile_position_gtts(lp, None)
                        _write_swing_live(live_positions)
                        s_stop = (lp.get("stop_loss") or lp.get("stop_loss_price"))
                        if not rep.get("protected"):
                            why = "; ".join(str(f.get("error")) for f in rep.get("failed", [])) \
                                  or "no stop level on the position"
                            _tg(f"🚨 <b>{symbol}: stop GTT FAILED after fill</b>\n"
                                f"Bought {fill_qty} @ ₹{fill_price:.2f} — place a stop "
                                f"at ₹{s_stop} manually on Kite. ({why})")
                        else:
                            legs = " · ".join(
                                f"₹{p['stop']:.0f}/₹{p['target']:.0f} × {p['qty']}sh"
                                if p.get("target") else
                                f"stop-only ₹{p['stop']:.0f} × {p['qty']}sh"
                                for p in rep.get("placed", []))
                            _tg(f"🛡 <b>{symbol}: OCO exits armed on fill</b>\n{legs}")
                        print(f"✅ Enter-Now backstop armed OCO GTTs: {symbol}")

                # ── India monthly queue: auto-add to live portfolio ────
                iq = _read_india_queue()
                i_entry = iq.get(ticker_ns) or iq.get(symbol)
                i_key   = ticker_ns if ticker_ns in iq else (symbol if symbol in iq else None)

                if i_entry and i_entry.get("action") == "BUY" and i_entry.get("status") in ("queued", "order_placed"):
                    from datetime import datetime as _dt
                    live = _read_live_ind()
                    stock_rec = {
                        "ticker":       ticker_ns,
                        "name":         i_entry.get("name", symbol),
                        "buy_price":    fill_price,
                        "price":        fill_price,
                        "approx_shares": fill_qty,
                        "allocation_inr": round(fill_price * fill_qty, 2),
                        "buy_date":     _dt.now().strftime("%Y-%m-%d"),
                    }
                    # Avoid duplicate
                    already = any(
                        s.get("ticker") == ticker_ns
                        for b in live.values()
                        for s in b.get("stocks", [])
                    )
                    if not already:
                        live.setdefault("top_picks", {"label": "Monthly Top Picks", "stocks": []})
                        live["top_picks"].setdefault("stocks", []).append(stock_rec)
                        _write_live_ind(live)
                        print(f"✅ India auto-add: {symbol} {fill_qty}sh @ ₹{fill_price} → live portfolio")

                    if i_key:
                        trail_atr  = i_entry.get("trail_atr")
                        tsl_gtt_id = None
                        tsl_stop   = None
                        if trail_atr:
                            tsl_stop = round(fill_price - float(trail_atr), 2)
                            tsl_gtt_id, tsl_err = _place_sell_gtt(
                                symbol, tsl_stop, fill_qty, fill_price)
                            if tsl_gtt_id:
                                print(f"✅ India TSL GTT: {symbol} ₹{tsl_stop} qty={fill_qty} → id={tsl_gtt_id}")
                            else:
                                print(f"🚨 India TSL GTT failed: {symbol} — {tsl_err}")
                                _tg(
                                    f"🚨 <b>{symbol}: stop GTT FAILED after fill</b>\n"
                                    f"Bought {fill_qty} @ ₹{fill_price:.2f} but the "
                                    f"stop-loss GTT at ₹{tsl_stop} could not be "
                                    f"placed ({tsl_err}).\n\n"
                                    f"⚠️ Set the GTT manually on Kite NOW."
                                )
                        iq[i_key].update({
                            "status":     "filled",
                            "fill_price": fill_price,
                            "fill_qty":   fill_qty,
                            "stop_qty":   fill_qty,
                            "trail_high": fill_price,
                            "tsl_stop":   tsl_stop,
                            "gtt_id":     tsl_gtt_id,
                            "order_id":   order_id,
                        })
                        _write_india_queue(iq)

        # ── Swing SELL fills: auto-adjust GTTs + Telegram ──────────────
        # (full processing lives in _process_swing_sell, shared with the
        #  /swing/reconcile-sells polling backstop)
        if status == "COMPLETE" and side == "SELL" and avg_price:
            try:
                fill_price = float(avg_price)
                fill_qty   = int(data.get("filled_quantity") or qty or 0)
            except (TypeError, ValueError):
                fill_price, fill_qty = 0, 0
            if fill_qty > 0:
                _process_swing_sell(symbol, order_id, fill_price, fill_qty)

        # ── India SELL fills: remove/reduce shares in live portfolio ──
        if status == "COMPLETE" and side == "SELL" and avg_price:
            try:
                fill_price = float(avg_price)
                fill_qty   = int(data.get("filled_quantity") or qty or 0)
            except (TypeError, ValueError):
                fill_price, fill_qty = 0, 0

            if fill_qty > 0:
                iq = _read_india_queue()
                ticker_ns = f"{symbol}.NS"
                i_entry = iq.get(ticker_ns) or iq.get(symbol)
                i_key   = ticker_ns if ticker_ns in iq else (symbol if symbol in iq else None)

                if i_entry and i_entry.get("action") == "SELL" and i_entry.get("status") in ("queued", "order_placed"):
                    live = _read_live_ind()
                    for b in live.values():
                        for s in b.get("stocks", []):
                            if s.get("ticker") == ticker_ns:
                                held = int(s.get("approx_shares", 0))
                                remaining = held - fill_qty
                                if remaining <= 0:
                                    b["stocks"] = [x for x in b["stocks"] if x.get("ticker") != ticker_ns]
                                else:
                                    s["approx_shares"] = remaining
                                    s["allocation_inr"] = round(remaining * fill_price, 2)
                                print(f"✅ India SELL: {symbol} {fill_qty}sh sold, {max(0,remaining)} remaining")
                    _write_live_ind(live)
                    if i_key:
                        iq[i_key].update({"status": "filled", "fill_price": fill_price, "order_id": order_id})
                        _write_india_queue(iq)
    except Exception as e:
        print(f"⚠️  Kite postback error: {e}")

    return jsonify({"status": "ok"}), 200


# ════════════════════════════════════════════════════════════════
#  INDIA MONTHLY QUEUE — automated buy/sell orders
# ════════════════════════════════════════════════════════════════

_india_queue: dict = {}  # keyed by ticker e.g. "RELIANCE.NS"


def _read_india_queue() -> dict:
    global _india_queue
    data = _load_json(INDIA_QUEUE_FILE)
    _india_queue = data if isinstance(data, dict) else {}
    return _india_queue


def _write_india_queue(q: dict):
    global _india_queue
    _india_queue = q
    _save_json(INDIA_QUEUE_FILE, q)


@app.route("/india/queue", methods=["GET", "OPTIONS"])
def india_queue_get():
    """Return India monthly order queue. Optional ?status= or ?action= filter."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    q = _read_india_queue()
    status_filter = request.args.get("status", "")
    action_filter = request.args.get("action", "")
    if status_filter:
        q = {k: v for k, v in q.items() if v.get("status") == status_filter}
    if action_filter:
        q = {k: v for k, v in q.items() if v.get("action") == action_filter}
    return jsonify({"queue": list(q.values()), "count": len(q)})


@app.route("/india/queue", methods=["POST"])
def india_queue_add():
    """Add or replace a ticker in the India queue."""
    try:
        entry = request.get_json(force=True) or {}
        ticker = entry.get("ticker")
        if not ticker:
            return jsonify({"error": "ticker required"}), 400
        from datetime import datetime as _dt
        q = _read_india_queue()
        entry.setdefault("queued_at", _dt.now().isoformat())
        entry.setdefault("status", "queued")
        q[ticker] = entry
        _write_india_queue(q)
        print(f"✅ India queue: {entry.get('action','?')} {ticker} qty={entry.get('quantity')}")
        return jsonify({"status": "ok", "ticker": ticker, "count": len(q)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/india/queue/remove", methods=["POST", "OPTIONS"])
def india_queue_remove():
    """Remove a ticker from the India queue."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        ticker = (request.get_json(force=True) or {}).get("ticker")
        if not ticker:
            return jsonify({"error": "ticker required"}), 400
        q = _read_india_queue()
        removed = ticker in q
        q.pop(ticker, None)
        _write_india_queue(q)
        print(f"✅ India queue: removed {ticker}")
        return jsonify({"status": "ok", "removed": removed, "count": len(q)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _india_protect_positions() -> list:
    """Monthly holdings that should have a resting stop, as position-like
    dicts the shared GTT reconciler understands.

    Monthly protection state lives in the INDIA QUEUE (trail_atr, tsl_stop,
    gtt ids) while the shares themselves live in the live portfolio, so
    this joins the two: a filled BUY queue entry supplies the stop level,
    the live portfolio confirms the quantity still held."""
    held = {}
    for bucket in (_read_live_ind() or {}).values():
        if not isinstance(bucket, dict):
            continue
        for s in bucket.get("stocks", []):
            t = s.get("ticker")
            if t:
                held[t] = int(s.get("approx_shares") or 0)

    out = []
    for entry in (_read_india_queue() or {}).values():
        if entry.get("status") != "filled" or entry.get("action") not in ("BUY", None):
            continue
        ticker = entry.get("ticker")
        if not ticker:
            continue
        qty = held.get(ticker)
        if qty is None:
            continue          # sold / no longer held — nothing to protect
        if qty <= 0:
            continue
        pos = dict(entry)
        pos["ticker"]   = ticker
        pos["stop_qty"] = qty          # broker truth beats the queue's copy
        pos.setdefault("current_price", entry.get("fill_price"))
        out.append(pos)
    return out


@app.route("/india/ensure-gtts", methods=["POST", "OPTIONS"])
def india_ensure_gtts():
    """Guarantee every monthly holding has its trailing stop resting on
    Zerodha, verified against the broker's live GTT list.

    Same machinery as the swing side — plan, place what's missing, confirm
    it is really there — but monthly holds run behind a trailing ATR stop
    with no fixed target, so the triggers are single-leg. Idempotent."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        gtt_data, gstatus = _vps_get("/get-gtts")
        broker_listed = isinstance(gtt_data, dict) and "gtts" in gtt_data
        degraded_note = None
        by_symbol = {}
        if broker_listed:
            for g in (gtt_data.get("gtts") or []):
                if str(g.get("status", "")).lower() != "active":
                    continue
                if str(g.get("transaction_type", "")).upper() not in ("SELL", ""):
                    continue
                by_symbol.setdefault(str(g.get("symbol", "")).upper(), []).append(g)
        else:
            degraded_note = ((gtt_data or {}).get("error")
                             or f"could not list GTTs from the broker (HTTP {gstatus})")
            print(f"⚠️  india ensure-gtts degraded: {degraded_note}")

        positions = _india_protect_positions()
        report, failures, updates = [], [], []

        for pos in positions:
            ticker = pos["ticker"]
            symbol = (pos.get("nse_symbol")
                      or ticker.replace(".NS", "").replace(".BO", "")).upper()
            if not _oco_plan(pos):
                # Held, but we have no stop level to protect it with —
                # say so instead of silently reporting it fine.
                report.append({"ticker": ticker, "symbol": symbol,
                               "protected": False, "planned": 0,
                               "placed": [], "retired": [], "cancelled": [],
                               "failed": [{"error": "no stop level (no trail_atr "
                                                    "or tsl_stop) — set one manually"}]})
                failures.append(f"{symbol} — no stop level recorded; set a stop manually on Kite")
                continue
            existing = by_symbol.get(symbol, []) if broker_listed else None
            rep = _reconcile_position_gtts(pos, existing)
            for f in rep["failed"]:
                failures.append(f"{symbol} stop ₹{f['stop']} × {f['qty']} — {f['error']}")
                print(f"🚨 india ensure-gtts: {symbol} FAILED — {f['error']}")
            if rep["placed"] or rep["retired"]:
                updates.append({"ticker": ticker,
                                "gtt_ids": pos.get("gtt_ids") or [],
                                "gtt_id": pos.get("gtt_id"),
                                "stop_qty": pos.get("stop_qty")})
            report.append(rep)

        if updates:
            q = _read_india_queue()
            for u in updates:
                if u["ticker"] in q:
                    q[u["ticker"]].update({k: v for k, v in u.items() if k != "ticker"})
            _write_india_queue(q)

        # Confirm new triggers really exist at the broker (a returned id is
        # not proof the trigger is resting).
        placed_ids = [str(p["gtt_id"]) for r in report for p in r.get("placed", [])]
        resting = None
        if placed_ids and broker_listed:
            recheck, _ = _vps_get("/get-gtts")
            if isinstance(recheck, dict) and "gtts" in recheck:
                active = [g for g in (recheck.get("gtts") or [])
                          if str(g.get("status", "")).lower() == "active"]
                live_ids = {str(g.get("gtt_id")) for g in active}
                resting = [{"symbol": g.get("symbol"), "gtt_id": g.get("gtt_id"),
                            "trigger_values": g.get("trigger_values"),
                            "quantity": g.get("quantity")} for g in active]
                for r in report:
                    ghosts = [p for p in r.get("placed", [])
                              if str(p["gtt_id"]) not in live_ids]
                    if ghosts:
                        r["protected"] = False
                        failures.append(f"{r['symbol']} — broker accepted GTT "
                                        f"{ghosts[0]['gtt_id']} but it is not active")

        audit = []
        if broker_listed:
            fresh, _ = _vps_get("/get-gtts")
            live_list = (fresh or {}).get("gtts") if isinstance(fresh, dict) else None
            if live_list is None:
                live_list = [g for gs in by_symbol.values() for g in gs]
            for pos in positions:
                audit += _audit_protection(pos, live_list)
        if audit:
            for a in audit:
                print(f"🚨 PROTECTION AUDIT: {a}")
            failures += audit

        unprotected = [r for r in report if not r.get("protected")]
        placed_any  = sum(len(r.get("placed", [])) for r in report)
        retired     = [x for r in report for x in r.get("retired", [])]
        if failures:
            _tg(("🚨 <b>Monthly protection PROBLEM</b>\n" if audit else
                 "🚨 <b>Unprotected monthly holding(s)</b>\n")
                + "\n".join(f"  • {f}" for f in failures)
                + ("\n\n⚠️ Check Orders → GTT on Kite and fix these NOW — "
                   "the holding is not protected the way the app thinks."
                   if audit else
                   "\n\n⚠️ Place these stop-losses manually on Kite NOW."))
        return jsonify({"status": "ok", "positions": len(report),
                        "audit": audit,
                        "gtts_placed": placed_any,
                        "gtts_retired": len(retired), "retired": retired,
                        "unprotected": [r["symbol"] for r in unprotected],
                        "broker_verified": broker_listed,
                        "warning": degraded_note,
                        "resting_gtts": resting,
                        "report": report})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/india/stop-status", methods=["GET", "OPTIONS"])
def india_stop_status():
    """Read-only: how many monthly holdings currently have a stop resting
    at the broker. Deliberately places nothing — the dashboard shows this
    on load, and loading a page must never send orders."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        gtt_data, gstatus = _vps_get("/get-gtts")
        if not (isinstance(gtt_data, dict) and "gtts" in gtt_data):
            return jsonify({"error": (gtt_data or {}).get("error",
                                      f"could not list GTTs (HTTP {gstatus})")}), 200
        by_symbol = {}
        for g in (gtt_data.get("gtts") or []):
            if str(g.get("status", "")).lower() != "active":
                continue
            by_symbol.setdefault(str(g.get("symbol", "")).upper(), []).append(g)

        total, protected, unprotected = 0, 0, []
        for pos in _india_protect_positions():
            total += 1
            symbol = (pos.get("nse_symbol")
                      or pos["ticker"].replace(".NS", "").replace(".BO", "")).upper()
            plan = _oco_plan(pos)
            if not plan:
                unprotected.append(symbol)
                continue
            stop = float(plan[0][0])
            covered = any(
                abs(float(t) - stop) / stop <= 0.005
                for g in by_symbol.get(symbol, [])
                for t in (g.get("trigger_values") or []))
            if covered:
                protected += 1
            else:
                unprotected.append(symbol)
        return jsonify({"total": total, "protected": protected,
                        "unprotected": unprotected})
    except Exception as e:
        return jsonify({"error": str(e)}), 200


@app.route("/india/trail-stop", methods=["POST", "OPTIONS"])
def india_trail_stop():
    """Ratchet a monthly holding's trailing stop UP on Zerodha.

    MODIFIES the resting trigger rather than cancel-then-place, so the
    holding is never momentarily unprotected — the old trailing_stop cron
    cancelled first and left a gap on every new high. Refuses to lower.

    Body: {ticker, new_stop, [last_price]}"""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err
    try:
        data   = request.get_json(force=True) or {}
        ticker = str(data.get("ticker") or "").strip()
        if ticker and not ticker.endswith((".NS", ".BO")):
            ticker = f"{ticker}.NS"
        symbol = ticker.replace(".NS", "").replace(".BO", "").upper()
        try:
            new_stop = float(data.get("new_stop") or 0)
        except (TypeError, ValueError):
            new_stop = 0
        if not symbol or new_stop <= 0:
            return jsonify({"error": "ticker and new_stop required"}), 400

        q = _read_india_queue()
        key = next((k for k in (ticker, symbol) if k in q), None)
        if not key:
            return jsonify({"error": f"no monthly queue entry for {symbol}"}), 404
        entry = q[key]

        current_stop = max(float(entry.get("tsl_stop") or 0),
                           float(entry.get("stop_loss") or 0))
        if new_stop <= current_stop:
            return jsonify({"status": "unchanged",
                            "message": f"new stop ₹{new_stop} is not above the "
                                       f"current ₹{current_stop} — stops only ratchet up",
                            "current_stop": current_stop})

        qty = int(entry.get("stop_qty") or entry.get("fill_qty")
                  or entry.get("quantity") or 0)
        if qty <= 0:
            return jsonify({"error": "no quantity recorded for this holding"}), 400

        last_px = data.get("last_price") or entry.get("fill_price")
        if not last_px:
            quote, _ = _vps_get(f"/get-quote?symbol={_q(symbol)}")
            last_px = ((quote or {}).get(symbol) or {}).get("last_price")
        if not last_px:
            return jsonify({"error": "no last_price available"}), 502

        gtt_data, _ = _vps_get("/get-gtts")
        mine = []
        if isinstance(gtt_data, dict) and "gtts" in gtt_data:
            mine = [g for g in (gtt_data.get("gtts") or [])
                    if str(g.get("symbol", "")).upper() == symbol
                    and str(g.get("status", "")).lower() == "active"]

        # Every tranche MUST end up on the same stop. Skipping one (because
        # the new stop sat above ITS target) left the position carrying two
        # different stops, and the higher one then fired on a pullback that
        # never reached any target. Clamp instead: keep the raise just below
        # the nearest target so it can be applied to every tranche.
        _targets = [sorted(float(t) for t in (g.get("trigger_values") or []))[-1]
                    for g in mine if len(g.get("trigger_values") or []) == 2]
        if _targets:
            _ceiling = round(min(_targets) - 0.05, 2)
            if new_stop >= _ceiling:
                print(f"↧ Trail for {symbol} clamped ₹{new_stop} → ₹{_ceiling} "
                      f"(must stay below the nearest target ₹{min(_targets)})")
                new_stop = _ceiling
                if new_stop <= current_stop:
                    return jsonify({"status": "unchanged",
                                    "message": f"stop is already at its ceiling just "
                                               f"below the nearest target ₹{min(_targets)}",
                                    "current_stop": current_stop})

        moved, errors = [], []
        for g in mine:
            trg = sorted(float(t) for t in (g.get("trigger_values") or []))
            if not trg:
                continue
            two_leg = len(trg) == 2
            target  = trg[-1] if two_leg else None
            if two_leg and new_stop >= target:
                errors.append(f"GTT {g.get('gtt_id')}: new stop ₹{new_stop} is at or "
                              f"above its target ₹{target} — left alone")
                continue
            leg_qty = max(1, int(g.get("quantity") or qty) // (2 if two_leg else 1))
            triggers = [new_stop]
            legs = [{"transaction_type": "SELL", "quantity": leg_qty,
                     "product": "CNC", "order_type": "LIMIT",
                     "price": round(new_stop * 0.995, 2)}]
            if two_leg:
                triggers.append(target)
                legs.append({"transaction_type": "SELL", "quantity": leg_qty,
                             "product": "CNC", "order_type": "LIMIT",
                             "price": round(target * 0.995, 2)})
            result, _st = _vps_post("/modify-gtt", {
                "gtt_id": g.get("gtt_id"), "symbol": symbol,
                "trigger_type": "two-leg" if two_leg else "single",
                "trigger_values": triggers, "last_price": float(last_px),
                "orders": legs,
            })
            if (result or {}).get("error"):
                errors.append(f"GTT {g.get('gtt_id')}: {result['error']}")
            else:
                moved.append(g.get("gtt_id"))

        action = "modified"
        if not moved:
            # Nothing to modify — place fresh protection at the new level
            # so the ratchet still happens rather than silently failing.
            pos = dict(entry)
            pos.update({"ticker": ticker, "stop_qty": qty, "tsl_stop": new_stop,
                        "current_price": last_px})
            rep = _reconcile_position_gtts(pos, mine or None)
            if not rep.get("protected"):
                return jsonify({"error": "could not move stop: "
                                         + "; ".join(errors or ["no GTT to modify"]),
                                "detail": rep}), 502
            moved  = rep.get("gtt_ids") or []
            action = "replaced"

        entry.update({"tsl_stop": new_stop, "trail_high": max(
            float(entry.get("trail_high") or 0), float(last_px)),
            "gtt_ids": moved, "gtt_id": moved[0] if moved else None,
            "stop_qty": qty})
        q[key] = entry
        _write_india_queue(q)

        print(f"📈 Monthly trail stop {action}: {symbol} ₹{current_stop} → ₹{new_stop}")
        return jsonify({"status": "ok", "action": action, "gtt_ids": moved,
                        "gtt_id": moved[0] if moved else None,
                        "old_stop": current_stop, "new_stop": new_stop,
                        "errors": errors})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/india/queue/update", methods=["POST", "OPTIONS"])
def india_queue_update():
    """Patch one or more India queue entries. Body: [{ticker, ...fields}] or {ticker, ...fields}."""
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        payload = request.get_json(force=True)
        updates = payload if isinstance(payload, list) else [payload]
        q = _read_india_queue()
        for upd in updates:
            ticker = upd.get("ticker")
            if ticker and ticker in q:
                q[ticker].update({k: v for k, v in upd.items() if k != "ticker"})
                print(f"✅ India queue: updated {ticker} → {upd.get('status', '?')}")
        _write_india_queue(q)
        return jsonify({"status": "ok", "updated": len(updates)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# ── Admin reset ───────────────────────────────────────────────────────────────

@app.route("/admin/reset", methods=["POST", "OPTIONS"])
def admin_reset():
    """
    Wipe all signals, picks, and advisory caches for a fresh start.
    Preserves: FII/DII history, live portfolio positions (India/US/Swing),
               trade history, performance history, swing sentiment history.
    Requires X-Upload-Token header (same token used for uploads).
    """
    if request.method == "OPTIONS":
        return jsonify({}), 200
    # _enforce_upload_token() is a no-op here — "/admin/reset" matches no
    # _WRITE_PATH_MARKERS entry, so the explicit path-independent check is
    # what actually protects this endpoint.
    auth_err = _require_upload_token()
    if auth_err:
        return auth_err

    global _signals_cache, _portfolio_cache, _picks_cache, _advisory_cache
    global _us_picks_cache, _us_advisory_cache, _perf_cache, _us_perf_cache
    global _live_cache, _history_cache, _swing_live_cache, _swing_history_cache

    # Clear all in-memory caches except FII/DII and US live
    _signals_cache       = {}
    _portfolio_cache     = {}
    _picks_cache         = {}
    _advisory_cache      = {}
    _us_picks_cache      = {}
    _us_advisory_cache   = {}
    _perf_cache          = []
    _us_perf_cache       = []
    _live_cache          = {}
    _history_cache       = []
    _swing_live_cache    = []
    _swing_history_cache = []

    # Files to delete
    wipe_files = [
        # Screener picks, advisories, queues
        "swing_candidates.json",
        "swing_queue.json",
        "india_queue.json",
        "monthly_advisory.json",
        "rebalance_report.json",
        "us_monthly_advisory.json",
        "us_portfolio_picks.json",
        # Performance / P&L history
        "performance_history.json",
        "us_performance_history.json",
        # India live portfolio + trade history
        "portfolio_live.json",
        "trade_history.json",
        # Swing live positions + history
        "swing_live.json",
        "swing_history.json",
    ]

    deleted, skipped = [], []
    for fname in wipe_files:
        path = os.path.join(DATA_DIR, fname)
        if os.path.exists(path):
            os.remove(path)
            deleted.append(fname)
        else:
            skipped.append(fname)

    # Also delete screener portfolio_*.json picks files (not portfolio_live.json)
    import glob as _glob
    for path in _glob.glob(os.path.join(DATA_DIR, "portfolio_*.json")):
        if "live" not in os.path.basename(path):
            os.remove(path)
            deleted.append(os.path.basename(path))

    return jsonify({
        "status": "ok",
        "deleted": deleted,
        "skipped_not_found": skipped,
        "preserved": [
            "fiidii_history.json",
            "us_portfolio_live.json",
            "us_trade_history.json",
            "us_performance_history.json",
            "swing_sentiment_history.json",
            "swing_news_sentiment.json",
            "monthly_earnings_sentiment.json",
            "policy_signals.json",
            "news_signals.json",
            "llm_synthesis.json",
            "us_news_signals.json",
            "us_llm_synthesis.json",
        ],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
