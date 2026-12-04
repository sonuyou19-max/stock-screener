#!/usr/bin/env python3
"""
Kite order executor — Flask server running on Oracle VPS (static IP 80.225.201.62).
The static IP is required for SEBI-compliant API order routing.

Start manually:   python kite_executor.py
Start via systemd: see setup instructions below.

Endpoints:
  GET  /health            — liveness check
  POST /exchange-token    — called by Railway /kite/callback to swap request_token → access_token
  POST /place-order       — place a market/limit order on Kite
  POST /cancel-order      — cancel a pending order
  GET  /get-pnl           — positions + holdings + aggregate P&L
  GET  /get-orders        — today's order list
  POST /place-gtt         — place a GTT stop-loss order
  POST /cancel-gtt        — delete a GTT trigger by id
  GET  /get-quote         — live LTP for one or more NSE symbols
  GET  /get-historical    — daily OHLCV history for an NSE symbol (from Zerodha)
"""
import os
import re
import math
import json
import threading
import logging
from datetime import date, datetime, timedelta
from flask import Flask, request, jsonify
from kiteconnect import KiteConnect
try:
    from kiteconnect import KiteException
except ImportError:
    from kiteconnect.exceptions import KiteException
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

API_KEY          = os.environ["KITE_API_KEY"]
API_SECRET       = os.environ["KITE_API_SECRET"]
TOKEN_FILE       = os.path.join(BASE_DIR, "access_token.txt")
EXECUTOR_SECRET  = os.environ.get("EXECUTOR_SECRET", "")
# Every caller (the API and the entry/cancel/alerter crons) runs on this
# machine, so listen on loopback only. Anything else — the tailnet
# interface included — would reach order placement.
EXECUTOR_BIND    = os.environ.get("EXECUTOR_BIND", "127.0.0.1")

app = Flask(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
)
log = logging.getLogger(__name__)


def _check_auth():
    """Return a 401 Flask response if the shared secret doesn't match, else None."""
    if not EXECUTOR_SECRET:
        return None
    if request.headers.get("X-Executor-Secret", "") != EXECUTOR_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    return None


def _get_kite() -> KiteConnect:
    if not os.path.exists(TOKEN_FILE) or os.path.getsize(TOKEN_FILE) == 0:
        raise RuntimeError("access_token.txt missing — run token_refresh.py first")
    with open(TOKEN_FILE) as f:
        token = f.read().strip()
    kite = KiteConnect(api_key=API_KEY)
    kite.set_access_token(token)
    return kite


# ── Health ────────────────────────────────────────────────────────────────────

# Bumped whenever this file gains capabilities the API depends on, so a
# stale process can be identified instead of guessed at. `git pull`
# without restarting the service leaves the OLD code serving requests,
# which looked identical to a code bug from the dashboard's side.
EXECUTOR_VERSION = "2026.09.01-quote-full"


@app.route("/health")
def health():
    token_ok = os.path.exists(TOKEN_FILE) and os.path.getsize(TOKEN_FILE) > 0
    routes = sorted({r.rule for r in app.url_map.iter_rules()
                     if not r.rule.startswith("/static")})
    return jsonify({
        "status": "ok",
        "token_ready": token_ok,
        "version": EXECUTOR_VERSION,
        "routes": routes,
        "learned_ticks": dict(_tick_overrides),
        "started_from": BASE_DIR,
    })


# ── Token exchange (called by Railway after OAuth redirect) ───────────────────

@app.route("/exchange-token", methods=["POST"])
def exchange_token():
    """
    Railway's /kite/callback forwards the request_token here.
    We exchange it for an access_token and save it locally.
    """
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    request_token = data.get("request_token", "").strip()
    if not request_token:
        return jsonify({"error": "request_token required"}), 400
    try:
        kite = KiteConnect(api_key=API_KEY)
        session_data = kite.generate_session(request_token, api_secret=API_SECRET)
        access_token = session_data["access_token"]
        with open(TOKEN_FILE, "w") as f:
            f.write(access_token)
        os.chmod(TOKEN_FILE, 0o600)
        log.info("✅ Token exchanged via callback for user %s", session_data.get("user_id"))
        return jsonify({"status": "ok", "user_id": session_data.get("user_id")})
    except KiteException as e:
        log.error("Kite error during token exchange: %s", e)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        log.error("Token exchange failed: %s", e)
        return jsonify({"error": str(e)}), 500


# ── Place order ───────────────────────────────────────────────────────────────

@app.route("/place-order", methods=["POST"])
def place_order():
    """
    Body (JSON):
      symbol       — NSE trading symbol, e.g. "RELIANCE"
      side         — "BUY" or "SELL"
      quantity     — integer
      order_type   — "MARKET" (default) | "LIMIT" | "SL" | "SL-M"
      price        — required for LIMIT orders
      trigger_price — required for SL / SL-M orders
      product      — "CNC" (default, delivery) | "MIS" (intraday) | "NRML"
      exchange     — "NSE" (default) | "BSE"
      tag          — optional label (max 20 chars)
    """
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    symbol = data.get("symbol", "").strip().upper()
    if not symbol or not data.get("quantity"):
        return jsonify({"error": "symbol and quantity are required"}), 400
    try:
        kite       = _get_kite()
        order_type = data.get("order_type", "MARKET").upper()
        side       = data.get("side", "BUY").upper()
        exchange   = data.get("exchange", kite.EXCHANGE_NSE)
        price      = data.get("price")

        # Zerodha API rejects bare MARKET orders ("market protection" required).
        # Convert to a LIMIT order priced 0.5% through the market so it fills
        # immediately like a market order would, while satisfying the API.
        if order_type == "MARKET" and not price:
            try:
                ltp_data = kite.ltp(f"{exchange}:{symbol}")
                ltp = ltp_data[f"{exchange}:{symbol}"]["last_price"]
                if side == "BUY":
                    price = round(ltp * 1.005, 2)
                else:
                    price = round(ltp * 0.995, 2)
                order_type = "LIMIT"
                log.info(
                    "🔄 MARKET→LIMIT conversion: %s %s LTP=%.2f limit=%.2f",
                    side, symbol, ltp, price,
                )
            except Exception as ltp_err:
                log.warning("LTP fetch failed (%s) — attempting bare MARKET order", ltp_err)

        # Server-side safety net: snap any LIMIT/SL price to the script's
        # ACTUAL tick size (0.05 for most NSE equities, but 0.10/0.20/0.50
        # for some — e.g. SHRIRAMFIN is 0.10, EICHERMOT is 0.50). Zerodha
        # rejects any price that isn't a multiple of the script's tick.
        # Rounding happens inside _with_tick_retry so a rejection can be
        # re-rounded from these ORIGINAL values.
        _ensure_instruments(kite)          # make sure tick sizes are loaded
        trig = data.get("trigger_price")

        def _submit(price=None, trigger_price=None):
            return kite.place_order(
                variety=data.get("variety", kite.VARIETY_REGULAR),
                exchange=exchange,
                tradingsymbol=symbol,
                transaction_type=(
                    kite.TRANSACTION_TYPE_BUY
                    if side == "BUY"
                    else kite.TRANSACTION_TYPE_SELL
                ),
                quantity=int(data["quantity"]),
                product=data.get("product", kite.PRODUCT_CNC),
                order_type=order_type,
                price=price,
                trigger_price=trigger_price,
                tag=(data.get("tag", "eq-advisor") or "eq-advisor")[:20],
            )

        # Retry once with the real tick if Zerodha rejects purely on tick
        # size — the instruments dump under-reports it for some scripts.
        _prices = {"price": price, "trigger_price": trig}
        order_id = _with_tick_retry(symbol, _prices, _submit)
        price, trig = _prices["price"], _prices["trigger_price"]
        log.info(
            "✅ Order placed: %s  %s %s  price=%s  qty=%s  order_id=%s",
            side, symbol, order_type, price,
            data.get("quantity"), order_id,
        )
        return jsonify({"order_id": order_id, "status": "placed"})
    except KiteException as e:
        log.error("Kite error: %s", e)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        log.error("place_order error: %s", e)
        return jsonify({"error": str(e)}), 500


# ── Cancel order ──────────────────────────────────────────────────────────────

@app.route("/cancel-order", methods=["POST"])
def cancel_order():
    """Body: { order_id, variety (optional) }"""
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    order_id = data.get("order_id", "").strip()
    if not order_id:
        return jsonify({"error": "order_id required"}), 400
    try:
        kite = _get_kite()
        kite.cancel_order(
            variety=data.get("variety", kite.VARIETY_REGULAR),
            order_id=order_id,
        )
        log.info("✅ Order cancelled: %s", order_id)
        return jsonify({"status": "cancelled", "order_id": order_id})
    except KiteException as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── P&L ───────────────────────────────────────────────────────────────────────

@app.route("/get-pnl", methods=["GET"])
def get_pnl():
    """Returns positions, holdings, and aggregate P&L summary."""
    err = _check_auth()
    if err:
        return err
    try:
        kite = _get_kite()
        positions = kite.positions()
        holdings  = kite.holdings()

        day_pnl = sum(
            float(p.get("pnl") or 0)
            for p in positions.get("day", [])
        )
        holdings_pnl = sum(
            float(h.get("pnl") or 0)
            for h in holdings
        )

        return jsonify({
            "positions": positions,
            "holdings":  holdings,
            "summary": {
                "day_pnl":      round(day_pnl, 2),
                "holdings_pnl": round(holdings_pnl, 2),
                "total_pnl":    round(day_pnl + holdings_pnl, 2),
            },
        })
    except KiteException as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Orders list ───────────────────────────────────────────────────────────────

@app.route("/get-orders", methods=["GET"])
def get_orders():
    """Today's order book."""
    err = _check_auth()
    if err:
        return err
    try:
        return jsonify({"orders": _get_kite().orders()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── GTT (Good Till Triggered) ─────────────────────────────────────────────────

@app.route("/get-quote", methods=["GET"])
def get_quote():
    """
    Fetch live last-traded price(s) from Zerodha.
    Query param: symbol=RELIANCE  or  symbol=RELIANCE,TCS,INFY
    Exchange defaults to NSE; prefix with BSE: to override.
    Returns: { "RELIANCE": { "last_price": 1452.30, "exchange": "NSE" }, ... }
    """
    err = _check_auth()
    if err:
        return err
    raw = request.args.get("symbol", "").strip().upper()
    if not raw:
        return jsonify({"error": "symbol query param required"}), 400
    try:
        kite = _get_kite()
        symbols = [s.strip() for s in raw.split(",") if s.strip()]
        # kite.ltp accepts "NSE:RELIANCE" format
        keys = []
        for s in symbols:
            keys.append(s if ":" in s else f"NSE:{s}")
        # ?full=1 → kite.quote() instead of ltp(), which also carries the
        # previous close. Callers that compare a live price against levels
        # (the alerter's stop/target checks) need the day change, and LTP
        # alone cannot give it.
        result = {}
        if request.args.get("full"):
            data = kite.quote(keys)
            for key, val in data.items():
                exchange, sym = key.split(":", 1)
                ohlc = val.get("ohlc") or {}
                last = val.get("last_price")
                prev = ohlc.get("close")
                try:
                    chg = round((float(last) - float(prev)) / float(prev) * 100, 2) \
                          if last and prev else 0.0
                except (TypeError, ValueError, ZeroDivisionError):
                    chg = 0.0
                result[sym] = {
                    "last_price": last,
                    "prev_close": prev,
                    "change_pct": chg,
                    "open": ohlc.get("open"), "high": ohlc.get("high"),
                    "low":  ohlc.get("low"),
                    "exchange": exchange,
                }
            return jsonify(result)

        data = kite.ltp(keys)
        for key, val in data.items():
            exchange, sym = key.split(":", 1)
            result[sym] = {
                "last_price": val.get("last_price"),
                "exchange":   exchange,
            }
        return jsonify(result)
    except KiteException as e:
        log.error("Kite quote error: %s", e)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        log.error("get_quote error: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route("/place-gtt", methods=["POST"])
def place_gtt():
    """
    Place a GTT stop-loss order (stays on Zerodha servers up to 1 year).
    Body:
      symbol         — NSE trading symbol
      trigger_values — list of trigger prices, e.g. [450.0]
      last_price     — current market price (required by Kite API)
      orders         — list of order dicts, e.g.:
                       [{"transaction_type":"SELL","quantity":10,
                         "product":"CNC","order_type":"LIMIT","price":448.0}]
      trigger_type   — "single" (default) | "two-leg"
      exchange       — "NSE" (default)
    """
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    required = ["symbol", "trigger_values", "last_price", "orders"]
    missing = [k for k in required if not data.get(k)]
    if missing:
        return jsonify({"error": f"Missing required fields: {missing}"}), 400
    try:
        kite = _get_kite()
        sym = data["symbol"].strip().upper()
        # Snap trigger(s) and each order's LIMIT price to the script's real
        # tick size, or Zerodha 400s on non-0.05-tick scripts (e.g. 0.10).
        _ensure_instruments(kite)
        triggers = list(data["trigger_values"])          # raw; rounded below
        orders = [dict(o) for o in data["orders"]]
        # A GTT rejected on tick size leaves the position UNPROTECTED, so
        # the same learn-and-retry applies here: flatten trigger+leg
        # prices, retry once with the real tick if Zerodha tells us one.
        flat = {f"t{i}": v for i, v in enumerate(triggers)}
        flat.update({f"p{i}": o.get("price") for i, o in enumerate(orders)
                     if o.get("price") is not None})

        def _submit_gtt(**px):
            trg = [px[f"t{i}"] for i in range(len(triggers))]
            ords = []
            for i, o in enumerate(orders):
                o = dict(o)
                if f"p{i}" in px:
                    o["price"] = px[f"p{i}"]
                ords.append(o)
            return kite.place_gtt(
                trigger_type=_gtt_type(kite, data.get("trigger_type")),
                tradingsymbol=sym,
                exchange=data.get("exchange", "NSE"),
                trigger_values=trg,
                last_price=float(data["last_price"]),
                orders=ords,
            )

        gtt_id = _as_gtt_id(_with_tick_retry(sym, flat, _submit_gtt))
        log.info("✅ GTT placed: gtt_id=%s  symbol=%s  triggers=%s",
                 gtt_id, sym, [flat[f"t{i}"] for i in range(len(triggers))])
        return jsonify({"gtt_id": gtt_id, "status": "placed"})
    except KiteException as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _as_gtt_id(result):
    """Normalise what the SDK returns for a GTT to a plain id.

    kite.place_gtt()/modify_gtt() return {"trigger_id": 123}, not 123.
    Passing that dict on made the API store {'trigger_id': …} as the
    trigger id, so verifying it against Zerodha's list of plain integer
    ids never matched and a perfectly good GTT was reported missing."""
    if isinstance(result, dict):
        for k in ("trigger_id", "gtt_id", "id"):
            if result.get(k) is not None:
                return result[k]
        return None
    return result


def _gtt_type(kite, requested):
    """Map a requested trigger type to the SDK's constant. Two-leg (OCO)
    puts the stop and the target in ONE trigger, so whichever fires
    cancels the other automatically — no orphaned leg to clean up."""
    want = str(requested or "").strip().lower()
    if want in ("two-leg", "two_leg", "oco", "twoleg"):
        return getattr(kite, "GTT_TYPE_OCO", "two-leg")
    return getattr(kite, "GTT_TYPE_SINGLE", "single")


@app.route("/get-gtts", methods=["GET"])
def get_gtts():
    """List active GTT triggers. Lets the API verify what protection is
    ACTUALLY live on Zerodha rather than trusting the gtt_id we stored —
    an id can be stale (trigger already fired, or deleted by hand)."""
    err = _check_auth()
    if err:
        return err
    try:
        kite = _get_kite()
        out = []
        for g in (kite.get_gtts() or []):
            cond = g.get("condition") or {}
            orders = g.get("orders") or []
            out.append({
                "gtt_id":         g.get("id"),
                "status":         g.get("status"),
                "symbol":         cond.get("tradingsymbol"),
                "exchange":       cond.get("exchange"),
                "trigger_values": cond.get("trigger_values") or [],
                "last_price":     cond.get("last_price"),
                "quantity":       sum(int(o.get("quantity") or 0) for o in orders),
                "transaction_type": (orders[0].get("transaction_type") if orders else None),
            })
        return jsonify({"gtts": out, "count": len(out)})
    except KiteException as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 400
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


@app.route("/modify-gtt", methods=["POST"])
def modify_gtt():
    """Move an existing GTT's trigger (and limit price/qty).

    Zerodha has NO native trailing GTT — a trailing stop can only be
    simulated by modifying the resting GTT each time the trail ratchets
    up. Modifying keeps the same trigger id, so there is never a window
    where the position sits unprotected (delete-then-recreate has one).

    Body: {gtt_id, symbol, trigger_values:[…], last_price, orders:[…]}
    """
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    required = ["gtt_id", "symbol", "trigger_values", "last_price", "orders"]
    missing = [k for k in required if not data.get(k)]
    if missing:
        return jsonify({"error": f"Missing required fields: {missing}"}), 400
    try:
        kite = _get_kite()
        sym = data["symbol"].strip().upper()
        _ensure_instruments(kite)
        triggers = list(data["trigger_values"])          # raw; rounded below
        orders = [dict(o) for o in data["orders"]]
        flat = {f"t{i}": v for i, v in enumerate(triggers)}
        flat.update({f"p{i}": o.get("price") for i, o in enumerate(orders)
                     if o.get("price") is not None})

        def _submit_modify(**px):
            trg = [px[f"t{i}"] for i in range(len(triggers))]
            ords = []
            for i, o in enumerate(orders):
                o = dict(o)
                if f"p{i}" in px:
                    o["price"] = px[f"p{i}"]
                ords.append(o)
            return kite.modify_gtt(
                trigger_id=int(data["gtt_id"]),
                trigger_type=_gtt_type(kite, data.get("trigger_type")),
                tradingsymbol=sym,
                exchange=data.get("exchange", "NSE"),
                trigger_values=trg,
                last_price=float(data["last_price"]),
                orders=ords,
            )

        _modified = _as_gtt_id(_with_tick_retry(sym, flat, _submit_modify))
        final = [flat[f"t{i}"] for i in range(len(triggers))]
        log.info("✏️  GTT modified: id=%s symbol=%s → trigger=%s",
                 data["gtt_id"], sym, final)
        return jsonify({"status": "modified",
                        "gtt_id": _modified or data["gtt_id"],
                        "trigger_values": final})
    except KiteException as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 400
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


@app.route("/cancel-gtt", methods=["POST"])
def cancel_gtt():
    """Delete a GTT trigger by id. Body: {"gtt_id": 123456}"""
    err = _check_auth()
    if err:
        return err
    data = request.get_json(force=True) or {}
    gtt_id = data.get("gtt_id")
    if not gtt_id:
        return jsonify({"error": "gtt_id required"}), 400
    try:
        kite = _get_kite()
        kite.delete_gtt(trigger_id=int(gtt_id))
        log.info("🗑 GTT cancelled: %s", gtt_id)
        return jsonify({"status": "cancelled", "gtt_id": gtt_id})
    except KiteException as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 400
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


# ── Instrument token cache ────────────────────────────────────────────────────
# Tokens are stable (same symbol = same token indefinitely), but new listings
# and delistings mean we refresh once per calendar day on first use.

_inst_lock       = threading.Lock()
_inst_cache: dict = {}      # "RELIANCE" → instrument_token (int)
_tick_cache: dict = {}      # "RELIANCE" → tick_size (float, e.g. 0.05 / 0.10)
_inst_cache_date = None


def _ensure_instruments(kite: KiteConnect):
    global _inst_cache, _tick_cache, _inst_cache_date
    today = date.today()
    with _inst_lock:
        if _inst_cache_date == today and _inst_cache:
            return
        log.info("Refreshing NSE instruments cache…")
        instruments = kite.instruments("NSE")
        _inst_cache = {i["tradingsymbol"]: i["instrument_token"] for i in instruments}
        _tick_cache = {i["tradingsymbol"]: float(i.get("tick_size") or 0.05)
                       for i in instruments}
        _inst_cache_date = today
        log.info("Instrument cache: %d symbols", len(_inst_cache))


def _round_to_tick(symbol: str, price):
    """Snap a price to the symbol's ACTUAL tick size (0.05 for most NSE
    equities, but 0.10 / 0.20 / 0.50 for some). Zerodha rejects any price
    that isn't a multiple of the script's tick.

    Order of truth: a tick LEARNED from a Zerodha rejection beats the
    instruments dump, which is not always right — EICHERMOT is published
    with tick_size 0.05 while the exchange enforces 0.50, so orders
    rounded from the dump were rejected as 'Tick size for this script is
    0.50'. Learned ticks are persisted so they survive restarts and the
    daily instruments refresh."""
    if price is None:
        return None
    try:
        sym  = (symbol or "").strip().upper()
        tick = (_tick_overrides.get(sym)
                or _tick_cache.get(sym, 0.05) or 0.05)
        # Half-UP, not Python's bankers' rounding: round() sends an exact
        # midpoint to the nearest EVEN multiple, so 6543.25 with a 0.50
        # tick became 6543.00 (a quarter-rupee below the intended price)
        # instead of 6543.50. Prices should round predictably.
        return round(math.floor(float(price) / tick + 0.5) * tick, 2)
    except (TypeError, ValueError):
        return price


# ── Learned tick sizes ────────────────────────────────────────────────────────
# Zerodha's instruments dump under-reports the tick for some scripts. When an
# order is rejected we read the real tick out of the error text, remember it,
# and retry — so the same rejection can never happen twice for that symbol.

_TICK_OVERRIDE_FILE = os.path.join(BASE_DIR, "tick_overrides.json")
_tick_overrides: dict = {}


def _load_tick_overrides():
    global _tick_overrides
    try:
        with open(_TICK_OVERRIDE_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _tick_overrides = {str(k).upper(): float(v) for k, v in data.items()}
            if _tick_overrides:
                log.info("Loaded %d learned tick size(s)", len(_tick_overrides))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Could not read tick overrides: %s", e)


def _learn_tick(symbol: str, tick: float):
    """Remember a tick size Zerodha told us about, and persist it."""
    sym = (symbol or "").strip().upper()
    if not sym or not tick or tick <= 0:
        return
    with _inst_lock:
        _tick_overrides[sym] = float(tick)
        try:
            with open(_TICK_OVERRIDE_FILE, "w") as f:
                json.dump(_tick_overrides, f, indent=2, sort_keys=True)
        except Exception as e:
            log.warning("Could not persist tick override for %s: %s", sym, e)
    log.warning("📏 Learned tick size for %s: %s (instruments dump said %s)",
                sym, tick, _tick_cache.get(sym))


# Zerodha words this differently depending on WHICH price it rejected, so
# match on the phrase "tick size" plus the nearest number rather than on
# one exact sentence. Known real messages:
#   orders : "Tick size for this script is 0.50. Kindly enter price in the
#             multiple of tick size for this script"
#   GTTs   : "Trigger price should be a multiple of tick size 0.50."
# The number can sit on either side of the phrase, so try both.
_TICK_ERR_RES = (
    re.compile(r"tick\s*size[^0-9]{0,40}([0-9]*\.[0-9]+|[0-9]+)", re.I),
    re.compile(r"([0-9]*\.[0-9]+|[0-9]+)[^0-9]{0,20}tick\s*size", re.I),
)


def _tick_from_error(err) -> float:
    """Pull the real tick size out of a Zerodha tick-size rejection.
    Returns 0.0 when the error isn't about tick size at all (so the
    caller re-raises instead of retrying), or when the parsed value
    isn't a plausible tick."""
    text = str(err or "")
    if "tick size" not in text.lower():
        return 0.0
    for rx in _TICK_ERR_RES:
        m = rx.search(text)
        if not m:
            continue
        try:
            tick = float(m.group(1))
        except (TypeError, ValueError):
            continue
        # Sanity-bound it: a tick is a small positive price step. Parsing
        # some unrelated number out of the message and then rounding real
        # orders to it would be far worse than not retrying.
        if 0 < tick <= 100:
            return tick
    return 0.0


def _with_tick_retry(symbol: str, raw_prices: dict, submit):
    """Round `raw_prices` to the symbol's tick and submit. If Zerodha
    rejects it purely for tick size, learn the real tick, re-round FROM
    THE ORIGINAL values and retry ONCE.

    Re-rounding from the originals matters: rounding an already-rounded
    price compounds the error (6543.27 →0.05→ 6543.25 →0.50→ 6543.00,
    a quarter rupee below where it should land).

    Safe to retry: a tick-size rejection means the order was never
    created, so this cannot double-place. Any other error propagates
    untouched. `raw_prices` is updated in place with the values actually
    accepted, so the caller can log/return them."""
    rounded = {k: _round_to_tick(symbol, v) for k, v in raw_prices.items()}
    try:
        result = submit(**rounded)
        raw_prices.update(rounded)
        return result
    except Exception as e:
        real_tick = _tick_from_error(e)
        if not real_tick:
            raise
        _learn_tick(symbol, real_tick)
        fixed = {k: _round_to_tick(symbol, v) for k, v in raw_prices.items()}
        if fixed == rounded:
            raise
        log.warning("↻ Retrying %s with tick-corrected prices: %s → %s",
                    symbol, rounded, fixed)
        result = submit(**fixed)
        raw_prices.update(fixed)
        return result


_load_tick_overrides()


# ── Historical OHLCV ──────────────────────────────────────────────────────────

@app.route("/get-historical", methods=["GET"])
def get_historical():
    """
    Fetch daily OHLCV for one NSE symbol directly from Zerodha's data feed.
    Query params:
      symbol — NSE trading symbol without exchange suffix, e.g. RELIANCE
      days   — calendar days of history to fetch (default 400 ≈ 1 year of trading days)
    Returns:
      { "symbol": "RELIANCE", "rows": [{"date","open","high","low","close","volume"}, …] }
    """
    err = _check_auth()
    if err:
        return err
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return jsonify({"error": "symbol required"}), 400
    try:
        days = int(request.args.get("days", 400))
    except ValueError:
        days = 400
    try:
        kite = _get_kite()
        _ensure_instruments(kite)
        token = _inst_cache.get(symbol)
        if not token:
            return jsonify({"error": f"Instrument not found on NSE: {symbol}"}), 404

        to_dt   = datetime.now()
        from_dt = to_dt - timedelta(days=days)
        rows = kite.historical_data(
            instrument_token=token,
            from_date=from_dt,
            to_date=to_dt,
            interval="day",
            continuous=False,
            oi=False,
        )
        # Convert datetime objects to ISO strings so the response is JSON-serialisable
        clean = []
        for r in rows:
            clean.append({
                "date":   r["date"].isoformat() if hasattr(r["date"], "isoformat") else str(r["date"]),
                "open":   r["open"],
                "high":   r["high"],
                "low":    r["low"],
                "close":  r["close"],
                "volume": r["volume"],
            })
        log.info("Historical: %s  %d rows", symbol, len(clean))
        return jsonify({"symbol": symbol, "rows": clean})
    except KiteException as e:
        # Include the exception type so the caller can tell apart an expired
        # token (TokenException) from a missing historical-data subscription
        # (PermissionException) etc. — both otherwise read as a bare 400.
        log.error("Kite historical error for %s: %s: %s", symbol, type(e).__name__, e)
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 400
    except Exception as e:
        log.error("get_historical error for %s: %s", symbol, e)
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


if __name__ == "__main__":
    if not EXECUTOR_SECRET:
        # _check_auth() passes everything when the secret is empty.
        raise SystemExit("kite_executor.py: EXECUTOR_SECRET is empty — refusing to "
                         "serve order placement without it.")
    log.info("Kite executor starting on %s:5001 …", EXECUTOR_BIND)
    app.run(host=EXECUTOR_BIND, port=5001, debug=False)
