# -*- coding: utf-8 -*-
"""
Spread parser between Last Price and Index Price on perpetual futures of many
exchanges, with alerts split into per-exchange Telegram forum topics.

Exchanges:
  Bulk-polled (every INTERVAL seconds, with CONFIRM_SECONDS confirmation):
      Binance, Bybit, OKX, Gate, Bitget, MEXC, KuCoin, BingX, Aster, Hyperliquid
  Per-symbol threads (every *_INTERVAL, no confirmation): Apex, GRVT
  WebSocket thread (continuous, with confirmation): Lighter

Thresholds are asymmetric:
  - last ABOVE index (index below last) -> alert from +THRESHOLD_UP %
  - last BELOW index (index above last) -> alert from -THRESHOLD_DOWN %

Aster has an extra minimum 24h volume filter (illiquid/dead markets are skipped),
because thin order books there produce fake spreads.

Commands:
  python spread_bot.py           — run the monitor
  python spread_bot.py chatid    — print chat_id of chats where the bot has seen messages
  python spread_bot.py setup     — create a forum topic per enabled exchange, write topics.json
  python spread_bot.py cleanup   — delete forum topics of exchanges that are no longer enabled
  python spread_bot.py selftest  — offline check of the alert logic (no network)

Without TELEGRAM_TOKEN the monitor runs in console mode: alerts are printed, nothing is sent.

No exchange API keys needed — this is public market data.
"""

import os
import sys
import json
import time
import threading
import requests
from concurrent.futures import ThreadPoolExecutor

# ============================== SETTINGS ==============================

# --- Telegram (from environment variables, never hard-code the token) ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")

# Where to send alerts:
#   - if GROUP_CHAT_ID is set (forum supergroup) — split into topics from topics.json;
#   - otherwise send everything to TELEGRAM_CHAT_ID (channel/DM) without topics.
GROUP_CHAT_ID = os.environ.get("GROUP_CHAT_ID", "")        # e.g. "-1001234567890" (chatid command)
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")  # e.g. "@my_channel" or a user id
TOPICS_FILE = os.environ.get("TOPICS_FILE", "topics.json")  # per-exchange topic ids are stored here

# Optional button under every alert (e.g. your channel). Empty = do not add.
AD_CHANNEL_URL = os.environ.get("AD_CHANNEL_URL", "")
AD_CHANNEL_TITLE = os.environ.get("AD_CHANNEL_TITLE", "Channel")

def _env_float(name, default):
    """Number from an environment variable; a bad value falls back to the default."""
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        print(f"!! {name} is not a number — using {default}")
        return float(default)


# --- Thresholds (percent) ---
THRESHOLD_UP = _env_float("THRESHOLD_UP", 5.0)       # last above index (index below last)
THRESHOLD_DOWN = _env_float("THRESHOLD_DOWN", 5.0)   # last below index (index above last)

# --- Volume filters: skip coins with 24h quote volume below this (USDT) ---
ASTER_MIN_VOLUME_24H_USDT = 100_000
GATE_MIN_VOLUME_24H_USDT = 100_000

# --- Timings ---
INTERVAL = 5                 # how often to poll bulk exchanges, seconds
CONFIRM_SECONDS = 10         # spread must hold above threshold for at least this long
COOLDOWN_MINUTES = 60        # minimum gap between repeated alerts for the same coin
APEX_INTERVAL = 60           # Apex per-symbol sweep period, seconds
GRVT_INTERVAL = 60           # GRVT per-symbol sweep period, seconds

ONLY_USDT_PAIRS = True       # watch only USDT-quoted pairs (where the exchange separates them)

# --- Which exchanges to monitor (True/False) ---
ENABLE_BINANCE = True
ENABLE_BYBIT = True
ENABLE_OKX = True
ENABLE_GATE = True
ENABLE_BITGET = True
ENABLE_MEXC = True
ENABLE_KUCOIN = True
ENABLE_BINGX = False         # disabled: broken index on some tokens gives fake alerts
ENABLE_ASTER = True          # on trial: watch for hangs / bad index (volume-filtered)
ENABLE_HYPERLIQUID = True
ENABLE_APEX = False          # disabled: per-symbol polling + suspended contracts
ENABLE_GRVT = False          # disabled: per-symbol polling, unstable
ENABLE_LIGHTER = False       # disabled: WS keeps dropping

# Exchange order (topics are created in this order)
ALL_EXCHANGE_NAMES = [
    ("Binance", lambda: ENABLE_BINANCE),
    ("Bybit", lambda: ENABLE_BYBIT),
    ("OKX", lambda: ENABLE_OKX),
    ("Gate", lambda: ENABLE_GATE),
    ("Bitget", lambda: ENABLE_BITGET),
    ("MEXC", lambda: ENABLE_MEXC),
    ("KuCoin", lambda: ENABLE_KUCOIN),
    ("BingX", lambda: ENABLE_BINGX),
    ("Aster", lambda: ENABLE_ASTER),
    ("Hyperliquid", lambda: ENABLE_HYPERLIQUID),
    ("Apex", lambda: ENABLE_APEX),
    ("GRVT", lambda: ENABLE_GRVT),
    ("Lighter", lambda: ENABLE_LIGHTER),
]

# ======================================================================


# State shared across cycles/threads (protected by state_lock):
last_alert_time = {}   # {key: timestamp} — when the last alert was sent (cooldown)
breach_since = {}      # {key: (timestamp, sign)} — since when the spread has held over threshold
state_lock = threading.Lock()
EXCHANGE_TOPICS = {}   # {name: message_thread_id} — loaded from topics.json
# key looks like "Exchange:SYMBOL", e.g. "Binance:BTCUSDT"


def enabled_exchange_names():
    return [name for name, on in ALL_EXCHANGE_NAMES if on()]


# ------------------------- Telegram -------------------------

def tg_call(method, payload, retries=3):
    """Low-level Telegram Bot API call with retries. Returns parsed JSON or None."""
    if not TELEGRAM_TOKEN:
        print("!! TELEGRAM_TOKEN is not set (export it before running this command)")
        return None
    url =f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    for attempt in range(retries):
        try:
            r = requests.post(url, json=payload, timeout=15)
            data = r.json()
            if not data.get("ok"):
                print(f"[telegram] {method}: {data}")
            return data
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(2)
                continue
            print(f"[telegram] {method} failed after {retries} tries: {e}")
            return None


def send_telegram(chat_id, text, thread_id=None, buttons=None):
    """Send a message. thread_id — forum topic id; buttons — rows of inline buttons."""
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    data = tg_call("sendMessage", payload)
    return bool(data and data.get("ok"))


def send_alert(name, text, trade_url, trade_text):
    """Send an alert for an exchange: to its topic (if topics on) or to the fallback chat.
    Below the message — a trade button for the coin and the optional channel button.
    Console mode (no token or no chat): print the alert and report success."""
    if not TELEGRAM_TOKEN or not (GROUP_CHAT_ID or TELEGRAM_CHAT_ID):
        print(text.replace("<b>", "").replace("</b>", ""))
        if trade_url:
            print(f"  {trade_url}")
        return True
    rows = []
    if trade_url:
        rows.append([{"text": trade_text, "url": trade_url}])
    if AD_CHANNEL_URL:
        rows.append([{"text": f"📣 {AD_CHANNEL_TITLE}", "url": AD_CHANNEL_URL}])
    buttons = rows or None
    if GROUP_CHAT_ID:
        return send_telegram(GROUP_CHAT_ID, text, EXCHANGE_TOPICS.get(name), buttons)
    return send_telegram(TELEGRAM_CHAT_ID, text, None, buttons)


# ------------------------- Trade links -------------------------

def clean_symbol(sym):
    """Readable symbol: BTC-USDT-SWAP / BTC_USDT / BTC_USDT_Perp -> BTCUSDT."""
    s = sym.replace("-SWAP", "").replace("_Perp", "").replace("-Perp", "")
    return s.replace("_", "").replace("-", "")


def build_trade_url(name, sym):
    """Link to the coin's trading page on the given exchange."""
    urls = {
        "Binance":     f"https://www.binance.com/en/futures/{sym}",
        "Bybit":       f"https://www.bybit.com/trade/usdt/{sym}",
        "OKX":         f"https://www.okx.com/trade-swap/{sym.lower()}",
        "Gate":        f"https://www.gate.com/futures/USDT/{sym}",
        "Bitget":      f"https://www.bitget.com/futures/usdt/{sym}",
        "MEXC":        f"https://futures.mexc.com/exchange/{sym}",
        "KuCoin":      f"https://www.kucoin.com/futures/trade/{sym}",
        "BingX":       f"https://bingx.com/en/perpetual/{sym}",
        "Aster":       f"https://www.asterdex.com/en/trade/pro/futures/{sym}",
        "Hyperliquid": f"https://app.hyperliquid.xyz/trade/{sym}",
        "Apex":        f"https://omni.apex.exchange/trade/{sym}",
        "GRVT":        f"https://grvt.io/exchange/perpetual/{sym.replace('_Perp', '').replace('_', '-')}",
        "Lighter":     f"https://app.lighter.xyz/trade/{sym}",
    }
    return urls.get(name)


# ------------------------- Price sources (bulk) -------------------------
# Each function returns a dict {symbol: (index_price, last_price)}.

def _binance_like(base):
    premium = requests.get(base + "/fapi/v1/premiumIndex", timeout=10).json()
    index_map = {}
    for item in premium:
        try:
            idx = float(item["indexPrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            index_map[item["symbol"]] = idx
    tickers = requests.get(base + "/fapi/v1/ticker/price", timeout=10).json()
    last_map = {}
    for item in tickers:
        try:
            last_map[item["symbol"]] = float(item["price"])
        except (KeyError, ValueError, TypeError):
            continue
    result = {}
    for sym, idx in index_map.items():
        if sym not in last_map:
            continue
        if ONLY_USDT_PAIRS and not sym.endswith("USDT"):
            continue
        result[sym] = (idx, last_map[sym])
    return result


def fetch_binance():
    return _binance_like("https://fapi.binance.com")


def fetch_aster():
    """Aster (Binance-style). Only TRADING symbols, and 24h volume filter for live coins."""
    base = "https://fapi.asterdex.com"
    ei = requests.get(base + "/fapi/v1/exchangeInfo", timeout=10).json()
    tradable = {s["symbol"] for s in ei.get("symbols", []) if s.get("status") == "TRADING"}
    premium = requests.get(base + "/fapi/v1/premiumIndex", timeout=10).json()
    index_map = {}
    for item in premium:
        try:
            idx = float(item["indexPrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            index_map[item["symbol"]] = idx
    # ticker/24hr gives both last price and 24h quote volume
    tickers = requests.get(base + "/fapi/v1/ticker/24hr", timeout=10).json()
    result = {}
    for item in tickers:
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("USDT"):
            continue
        if sym not in tradable or sym not in index_map:
            continue
        try:
            last = float(item["lastPrice"])
            volume = float(item["quoteVolume"])
        except (KeyError, ValueError, TypeError):
            continue
        if volume < ASTER_MIN_VOLUME_24H_USDT:   # skip illiquid / dead markets
            continue
        result[sym] = (index_map[sym], last)
    return result


def fetch_bybit():
    url = "https://api.bybit.com/v5/market/tickers"
    data = requests.get(url, params={"category": "linear"}, timeout=10).json()
    result = {}
    for item in data.get("result", {}).get("list", []):
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("USDT"):
            continue
        try:
            idx = float(item["indexPrice"])
            last = float(item["lastPrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            result[sym] = (idx, last)
    return result


def fetch_okx():
    base = "https://www.okx.com"
    tickers = requests.get(
        base + "/api/v5/market/tickers", params={"instType": "SWAP"}, timeout=10
    ).json()
    last_map = {}
    for item in tickers.get("data", []):
        inst = item.get("instId", "")
        if ONLY_USDT_PAIRS and not inst.endswith("-USDT-SWAP"):
            continue
        try:
            last_map[inst] = float(item["last"])
        except (KeyError, ValueError, TypeError):
            continue
    idx_resp = requests.get(
        base + "/api/v5/market/index-tickers", params={"quoteCcy": "USDT"}, timeout=10
    ).json()
    index_map = {}
    for item in idx_resp.get("data", []):
        try:
            idx = float(item["idxPx"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            index_map[item["instId"] + "-SWAP"] = idx
    result = {}
    for inst, last in last_map.items():
        if inst in index_map:
            result[inst] = (index_map[inst], last)
    return result


def fetch_gate():
    data = requests.get("https://api.gateio.ws/api/v4/futures/usdt/tickers", timeout=10).json()
    result = {}
    for item in data:
        sym = item.get("contract", "")
        if ONLY_USDT_PAIRS and not sym.endswith("_USDT"):
            continue
        try:
            idx = float(item["index_price"])
            last = float(item["last"])
            volume = float(item.get("volume_24h_quote") or 0)   # 24h volume in USDT
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0 and volume >= GATE_MIN_VOLUME_24H_USDT:
            result[sym] = (idx, last)
    return result


def fetch_bitget():
    url = "https://api.bitget.com/api/v2/mix/market/tickers"
    data = requests.get(url, params={"productType": "USDT-FUTURES"}, timeout=10).json()
    result = {}
    for item in data.get("data", []):
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("USDT"):
            continue
        try:
            idx = float(item["indexPrice"])
            last = float(item["lastPr"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            result[sym] = (idx, last)
    return result


def fetch_mexc():
    data = requests.get("https://contract.mexc.com/api/v1/contract/ticker", timeout=10).json()
    result = {}
    for item in data.get("data", []):
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("_USDT"):
            continue
        try:
            idx = float(item["indexPrice"])
            last = float(item["lastPrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            result[sym] = (idx, last)
    return result


def fetch_kucoin():
    data = requests.get("https://api-futures.kucoin.com/api/v1/contracts/active", timeout=10).json()
    result = {}
    for item in data.get("data", []):
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("USDTM"):
            continue
        try:
            idx = float(item["indexPrice"])
            last = float(item["lastTradePrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            result[sym] = (idx, last)
    return result


def fetch_bingx():
    base = "https://open-api.bingx.com"
    t = requests.get(base + "/openApi/swap/v2/quote/ticker", timeout=10).json()
    last_map = {}
    for item in t.get("data", []):
        try:
            last_map[item["symbol"]] = float(item["lastPrice"])
        except (KeyError, ValueError, TypeError):
            continue
    p = requests.get(base + "/openApi/swap/v2/quote/premiumIndex", timeout=10).json()
    result = {}
    for item in p.get("data", []):
        sym = item.get("symbol", "")
        if ONLY_USDT_PAIRS and not sym.endswith("-USDT"):
            continue
        try:
            idx = float(item["indexPrice"])
        except (KeyError, ValueError, TypeError):
            continue
        if sym in last_map and idx > 0:
            result[sym] = (idx, last_map[sym])
    return result



def fetch_hyperliquid():
    # Hyperliquid has no plain last price — use midPx (mid of book); index = oraclePx
    r = requests.post("https://api.hyperliquid.xyz/info",
                      json={"type": "metaAndAssetCtxs"}, timeout=10).json()
    universe, ctxs = r[0]["universe"], r[1]
    result = {}
    for u, c in zip(universe, ctxs):
        if u.get("isDelisted"):
            continue
        try:
            idx = float(c["oraclePx"])
            last = float(c["midPx"])
        except (KeyError, ValueError, TypeError):
            continue
        if idx > 0:
            result[u["name"]] = (idx, last)
    return result


def active_exchanges():
    """Bulk-polled exchanges. Apex/GRVT/Lighter run in their own threads."""
    table = [
        ("Binance",     ENABLE_BINANCE,     fetch_binance),
        ("Bybit",       ENABLE_BYBIT,       fetch_bybit),
        ("OKX",         ENABLE_OKX,         fetch_okx),
        ("Gate",        ENABLE_GATE,        fetch_gate),
        ("Bitget",      ENABLE_BITGET,      fetch_bitget),
        ("MEXC",        ENABLE_MEXC,        fetch_mexc),
        ("KuCoin",      ENABLE_KUCOIN,      fetch_kucoin),
        ("BingX",       ENABLE_BINGX,       fetch_bingx),
        ("Aster",       ENABLE_ASTER,       fetch_aster),
        ("Hyperliquid", ENABLE_HYPERLIQUID, fetch_hyperliquid),
    ]
    return [(name, fn) for name, enabled, fn in table if enabled]


# ------------------------- Core logic -------------------------

def is_over_threshold(spread):
    if spread >= 0:
        return spread >= THRESHOLD_UP
    return spread <= -THRESHOLD_DOWN


def handle_symbol(name, sym, index_price, last_price, now, require_confirm):
    """Check one coin and, on a confirmed breach, send an alert. Thread-safe."""
    if index_price <= 0 or last_price <= 0:
        return   # no real price (market without trades) — skip
    key = f"{name}:{sym}"
    spread = (last_price - index_price) / index_price * 100.0
    cooldown_sec = COOLDOWN_MINUTES * 60

    with state_lock:
        if not is_over_threshold(spread):
            breach_since.pop(key, None)
            return

        held_for = 0
        if require_confirm:
            sign = 1 if spread > 0 else -1
            prev = breach_since.get(key)
            if prev is None or prev[1] != sign:
                breach_since[key] = (now, sign)   # start the hold timer
                return
            held_for = now - prev[0]
            if held_for < CONFIRM_SECONDS:
                return

        prev_alert = last_alert_time.get(key, 0)
        if now - prev_alert < cooldown_sec:
            return
        last_alert_time[key] = now   # mark immediately to avoid duplicates

    display = clean_symbol(sym)
    direction = "above" if spread > 0 else "below"
    # circle = position to open vs index: last above index -> short (red), below -> long (green)
    emoji = "🔴" if spread > 0 else "🟢"
    lines = [
        f"{emoji} <b>{display}</b> · {name}",
        f"Spread: <b>{spread:+.2f}%</b> (last {direction} index)",
    ]
    if held_for:
        lines.append(f"Holding: {int(held_for)}s")
    lines.append(f"Last:  {last_price:g}")
    lines.append(f"Index: {index_price:g}")

    print(f"[ALERT] {name} {sym}: {spread:+.2f}%")
    ok = send_alert(name, "\n".join(lines),
                    trade_url=build_trade_url(name, sym),
                    trade_text=f"📈 {display} on {name}")
    if not ok:
        # delivery failed — roll back cooldown so it retries on the next scan, not in 10 min
        with state_lock:
            if last_alert_time.get(key) == now:
                last_alert_time[key] = prev_alert
        print(f"[ALERT] {name} {sym}: delivery failed — will retry next scan")


def _fetch_one(item, retries=2):
    """Fetch a single exchange (used in the thread pool). Retries once on error or on an
    empty response (a bad/rate-limited reply parses to nothing). Returns (name, prices|None)."""
    name, fetch = item
    last_err = None
    for attempt in range(retries):
        try:
            prices = fetch()
            if prices:
                return name, prices
            last_err = "empty response (likely rate-limited or error page)"
        except Exception as e:
            last_err = e
        if attempt < retries - 1:
            time.sleep(1)
    print(f"[{name}] price fetch error: {last_err}")
    return name, None


def check_fast_once():
    """One pass over all bulk-polled exchanges — fetched in parallel so a slow/hanging
    exchange does not delay the others."""
    now = time.time()
    all_seen = set()
    totals = []

    exchanges = active_exchanges()
    with ThreadPoolExecutor(max_workers=max(1, len(exchanges))) as pool:
        fetched = list(pool.map(_fetch_one, exchanges))

    for name, prices in fetched:
        if prices is None:
            continue
        for sym, (index_price, last_price) in prices.items():
            all_seen.add(f"{name}:{sym}")
            handle_symbol(name, sym, index_price, last_price, now, require_confirm=True)
        totals.append(f"{name}:{len(prices)}")

    with state_lock:
        fast_names = {n for n, _ in active_exchanges()}
        for k in [k for k in breach_since
                  if k.split(":", 1)[0] in fast_names and k not in all_seen]:
            breach_since.pop(k, None)
    print(f"[{time.strftime('%H:%M:%S')}] scanned — " + ", ".join(totals))


# ------------------------- Apex (per-symbol thread) -------------------------

def apex_loop():
    while True:
        start = time.time()
        try:
            d = requests.get("https://omni.apex.exchange/api/v3/symbols", timeout=10).json()
            syms = [c["crossSymbolName"] for c in d["data"]["contractConfig"]["perpetualContract"]
                    if c.get("crossSymbolName", "").endswith("USDT") and c.get("enableTrade")]
        except Exception as e:
            print(f"[Apex] symbol list error: {e}")
            time.sleep(APEX_INTERVAL)
            continue
        for s in syms:
            tsym = s.replace("-", "")   # ticker format "BTCUSDT"
            try:
                r = requests.get("https://omni.apex.exchange/api/v3/ticker",
                                 params={"symbol": tsym}, timeout=10).json()
                row = r["data"][0]
                idx, last = float(row["indexPrice"]), float(row["lastPrice"])
                hi = float(row.get("highPrice24h") or 0)
                lo = float(row.get("lowPrice24h") or 0)
            except (KeyError, IndexError, ValueError, TypeError, requests.RequestException):
                continue
            # skip suspended/frozen: no price movement over 24h (high == low)
            if idx > 0 and hi > 0 and lo > 0 and hi != lo:
                handle_symbol("Apex", tsym, idx, last, time.time(), require_confirm=False)
            time.sleep(0.1)
        print(f"[{time.strftime('%H:%M:%S')}] Apex: swept {len(syms)} coins")
        if time.time() - start < APEX_INTERVAL:
            time.sleep(APEX_INTERVAL - (time.time() - start))


# ------------------------- GRVT (per-symbol thread) -------------------------

def grvt_loop():
    md = "https://market-data.grvt.io/full/v1"
    while True:
        start = time.time()
        try:
            r = requests.post(md + "/instruments",
                              json={"kind": ["PERPETUAL"], "is_active": True}, timeout=10).json()
            insts = [x["instrument"] for x in r["result"]]
        except Exception as e:
            print(f"[GRVT] instrument list error: {e}")
            time.sleep(GRVT_INTERVAL)
            continue
        for inst in insts:
            try:
                r = requests.post(md + "/ticker", json={"instrument": inst}, timeout=10).json()
                row = r["result"]
                idx, last = float(row["index_price"]), float(row["last_price"])
                bid = float(row.get("best_bid_price") or 0)
                ask = float(row.get("best_ask_price") or 0)
            except (KeyError, TypeError, ValueError, requests.RequestException):
                continue
            # tradable only if there is a live two-sided order book
            if idx > 0 and bid > 0 and ask > 0:
                handle_symbol("GRVT", inst, idx, last, time.time(), require_confirm=False)
            time.sleep(0.05)
        print(f"[{time.strftime('%H:%M:%S')}] GRVT: swept {len(insts)} instruments")
        if time.time() - start < GRVT_INTERVAL:
            time.sleep(GRVT_INTERVAL - (time.time() - start))


# ------------------------- Lighter (WebSocket thread) -------------------------

def lighter_loop():
    try:
        from websocket import create_connection
    except ImportError:
        print("[Lighter] websocket-client not installed (pip install websocket-client) — skipping")
        return
    ws_url = "wss://mainnet.zklighter.elliot.ai/stream"
    rest = "https://mainnet.zklighter.elliot.ai/api/v1/orderBooks"
    while True:
        try:
            books = requests.get(rest, timeout=10).json()["order_books"]
            market_ids = [b["market_id"] for b in books if b.get("status") == "active"]
            ws = create_connection(ws_url, timeout=15)
            for mid in market_ids:
                ws.send(json.dumps({"type": "subscribe", "channel": f"market_stats/{mid}"}))
            print(f"[Lighter] subscribed to {len(market_ids)} markets (WS)")
            while True:
                msg = ws.recv()
                if "market_stats" not in msg:
                    continue
                stats = json.loads(msg).get("market_stats")
                if not stats:
                    continue
                try:
                    idx = float(stats["index_price"])
                    last = float(stats["last_trade_price"])
                    bid = float(stats.get("best_bid_price") or 0)
                    ask = float(stats.get("best_ask_price") or 0)
                    sym = stats["symbol"]
                except (KeyError, ValueError, TypeError):
                    continue
                # tradable only with a live book and a real last price
                if idx > 0 and last > 0 and bid > 0 and ask > 0:
                    handle_symbol("Lighter", sym, idx, last, time.time(), require_confirm=True)
        except Exception as e:
            print(f"[Lighter] WS error: {e} — reconnecting in 10s")
            time.sleep(10)


# ------------------------- Telegram topics (setup) -------------------------

def load_topics():
    try:
        with open(TOPICS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_topics(topics):
    with open(TOPICS_FILE, "w", encoding="utf-8") as f:
        json.dump(topics, f, ensure_ascii=False, indent=2)


def cmd_chatid():
    """Print chat_id of chats where the bot has seen messages (for GROUP_CHAT_ID)."""
    data = tg_call("getUpdates", {})
    if not data:
        return
    seen = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("type")
    if not seen:
        print("No chats seen. Post something in the group (bot must be admin) and retry.")
    for cid, title in seen.items():
        print(f"chat_id = {cid}   ({title})")


def cmd_setup():
    """Create a forum topic per enabled exchange and write topics.json."""
    if not GROUP_CHAT_ID:
        print("Set GROUP_CHAT_ID first (forum supergroup id). Find it: python spread_bot.py chatid")
        return
    topics = load_topics()
    colors = [7322096, 16766590, 13338331, 9367192, 16749490, 16478047]
    for i, name in enumerate(enabled_exchange_names()):
        if name in topics:
            print(f"{name}: topic already exists (id {topics[name]})")
            continue
        data = tg_call("createForumTopic", {
            "chat_id": GROUP_CHAT_ID, "name": name, "icon_color": colors[i % len(colors)],
        })
        if data and data.get("ok"):
            tid = data["result"]["message_thread_id"]
            topics[name] = tid
            print(f"{name}: topic created (id {tid})")
        time.sleep(0.5)
    save_topics(topics)
    print(f"Done. Saved to {TOPICS_FILE}. Now run: python spread_bot.py")


def cmd_cleanup():
    """Delete forum topics of exchanges that are no longer enabled, and clean topics.json."""
    if not GROUP_CHAT_ID:
        print("GROUP_CHAT_ID is not set — nothing to clean.")
        return
    topics = load_topics()
    keep = set(enabled_exchange_names())
    removed = []
    for name in list(topics.keys()):
        if name in keep:
            continue
        data = tg_call("deleteForumTopic",
                       {"chat_id": GROUP_CHAT_ID, "message_thread_id": topics[name]})
        if data is None:
            # network error — keep it in the file so a re-run can retry
            print(f"{name}: network error — kept in file for retry")
            continue
        # ok, or ok:false because the topic is already gone — drop from file either way
        print(f"{name}: topic deleted" if data.get("ok") else f"{name}: already gone, dropping")
        topics.pop(name, None)
        removed.append(name)
        time.sleep(0.3)
    save_topics(topics)
    print(f"Cleanup done. Removed: {', '.join(removed) if removed else 'none'}")


# ------------------------- Run -------------------------

def main():
    global EXCHANGE_TOPICS
    names = enabled_exchange_names()
    if not names:
        print("!! No exchange is enabled.")
        return

    if not TELEGRAM_TOKEN or not (GROUP_CHAT_ID or TELEGRAM_CHAT_ID):
        print("Mode: console (set TELEGRAM_TOKEN and GROUP_CHAT_ID or TELEGRAM_CHAT_ID to send)")
    elif GROUP_CHAT_ID:
        EXCHANGE_TOPICS = load_topics()
        missing = [n for n in names if n not in EXCHANGE_TOPICS]
        if missing:
            print(f"!! No topics for: {', '.join(missing)}. Run: python spread_bot.py setup")
        print(f"Mode: forum topics (group {GROUP_CHAT_ID})")
    else:
        print(f"Mode: single chat {TELEGRAM_CHAT_ID} (topics off)")

    print(f"Bot started. Exchanges: {', '.join(names)}")
    print(f"Thresholds: +{THRESHOLD_UP}% / -{THRESHOLD_DOWN}% | Interval: {INTERVAL}s | "
          f"Confirm: {CONFIRM_SECONDS}s | Cooldown: {COOLDOWN_MINUTES}min")

    if ENABLE_APEX:
        threading.Thread(target=apex_loop, daemon=True).start()
    if ENABLE_GRVT:
        threading.Thread(target=grvt_loop, daemon=True).start()
    if ENABLE_LIGHTER:
        threading.Thread(target=lighter_loop, daemon=True).start()

    while True:
        check_fast_once()
        time.sleep(INTERVAL)


def cmd_selftest():
    """Offline check of the alert logic: confirmation hold, cooldown, sign flip, bad prices,
    delivery-failure rollback. Touches no network and no files."""
    global send_alert
    sent = []
    real_send = send_alert
    deliver = {"ok": True}

    def fake_send(name, text, trade_url, trade_text):
        sent.append((name, text))
        return deliver["ok"]

    send_alert = fake_send
    try:
        last_alert_time.clear()
        breach_since.clear()
        t = 1_000_000.0
        # below threshold -> nothing
        handle_symbol("Binance", "AAAUSDT", 100.0, 103.0, t, True)
        assert not sent and "Binance:AAAUSDT" not in breach_since
        # first breach only starts the hold timer
        handle_symbol("Binance", "AAAUSDT", 100.0, 106.0, t, True)
        assert not sent
        # still within CONFIRM_SECONDS -> nothing
        handle_symbol("Binance", "AAAUSDT", 100.0, 106.0, t + CONFIRM_SECONDS - 1, True)
        assert not sent
        # held long enough -> one alert
        handle_symbol("Binance", "AAAUSDT", 100.0, 106.0, t + CONFIRM_SECONDS, True)
        assert len(sent) == 1 and "+6.00%" in sent[0][1]
        # cooldown blocks a repeat
        handle_symbol("Binance", "AAAUSDT", 100.0, 107.0, t + CONFIRM_SECONDS + 60, True)
        assert len(sent) == 1
        # sign flip restarts the hold timer
        handle_symbol("Bybit", "BBBUSDT", 100.0, 106.0, t, True)
        handle_symbol("Bybit", "BBBUSDT", 100.0, 94.0, t + CONFIRM_SECONDS, True)
        assert len(sent) == 1
        handle_symbol("Bybit", "BBBUSDT", 100.0, 94.0, t + 2 * CONFIRM_SECONDS, True)
        assert len(sent) == 2 and "-6.00%" in sent[1][1]
        # zero / negative prices are ignored
        handle_symbol("OKX", "CCC-USDT-SWAP", 0.0, 10.0, t, False)
        handle_symbol("OKX", "CCC-USDT-SWAP", 10.0, 0.0, t, False)
        assert len(sent) == 2
        # failed delivery rolls back the cooldown, the next scan retries
        deliver["ok"] = False
        handle_symbol("Gate", "DDD_USDT", 100.0, 110.0, t, False)
        assert last_alert_time.get("Gate:DDD_USDT", 0) == 0
        deliver["ok"] = True
        handle_symbol("Gate", "DDD_USDT", 100.0, 110.0, t + 5, False)
        assert len(sent) == 4 and last_alert_time["Gate:DDD_USDT"] == t + 5
        # symbol cleanup for display
        assert clean_symbol("BTC-USDT-SWAP") == "BTCUSDT"
        assert clean_symbol("ETH_USDT_Perp") == "ETHUSDT"
    finally:
        send_alert = real_send
        last_alert_time.clear()
        breach_since.clear()
    print("selftest ok")


if __name__ == "__main__":
    # A Windows console in cp1251/cp866 cannot print emoji: replace them instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd in ("selftest", "--selftest"):
        cmd_selftest()
    elif cmd == "setup":
        cmd_setup()
    elif cmd == "chatid":
        cmd_chatid()
    elif cmd == "cleanup":
        cmd_cleanup()
    else:
        main()
