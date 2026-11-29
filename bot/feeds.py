#!/usr/bin/env python3
"""Live paper-data feeds. No wallets, no paid streams, no pump.fun firehose.

Stack (from /workspace/research/fastest-data-feeds.md + steering):
  (a) Launches: PumpDev subscribeNewToken (unmetered). If PUMPDEV_API_KEY is
      set, auth per connection, then subscribe. Anonymous otherwise.
  (b) Migrations: PumpPortal subscribeMigration as a cross-check/dedupe
      (one connection; never a connection per token).
  (c) Prices for OPEN positions and PENDING fills: Helius accountSubscribe at
      commitment "processed" on bonding-curve / PumpSwap vault accounts is the
      main price source (public mainnet WS if no HELIUS_API_KEY). With a
      PumpDev key, also subscribeTokenTrade for those same mints only, at most
      25 live subscriptions, within the 50k trade-msgs/month budget; usage is
      logged and trade subs stop at 45k to leave headroom. Never logsSubscribe
      the pump program, never stream all pump.fun transactions.
  (d) GeckoTerminal and Jupiter Price v3 are backup only (reconnect snapshots
      and when the account feed is down).

Writes data/recent_trades.jsonl, data/trade_cache.json, data/feed_launches.json,
data/feed_status.json, data/feed_latency.jsonl, data/feed_accounts.json.

Secrets are read from the environment and are never logged or put in URLs in logs.
"""
from __future__ import annotations

import asyncio, json, os, random, signal, struct, time, traceback
from collections import defaultdict

from common import BASE, iso, atomic_write_json, read_json

DATA = os.path.join(BASE, "data")
LOG = os.path.join(BASE, "logs", "feeds.log")
STATUS = os.path.join(DATA, "feed_status.json")
CACHE = os.path.join(DATA, "trade_cache.json")
LAUNCHES = os.path.join(DATA, "feed_launches.json")
ACCOUNTS = os.path.join(DATA, "feed_accounts.json")
TRADES = os.path.join(DATA, "recent_trades.jsonl")
LATLOG = os.path.join(DATA, "feed_latency.jsonl")
SCHEMA = os.path.join(DATA, "feed_schema.json")
WATCH_OUT = os.path.join(DATA, "feed_watch.json")

PORTAL_URL = "wss://pumpportal.fun/api/data"
PUMPDEV_URL = "wss://pumpdev.io/ws"
PUBLIC_WS = "wss://api.mainnet-beta.solana.com"
PUBLIC_HTTP = "https://api.mainnet-beta.solana.com"
HELIUS_WS_HOST = "wss://mainnet.helius-rpc.com"
HELIUS_HTTP_HOST = "https://mainnet.helius-rpc.com"
JUPITER_V3 = "https://api.jup.ag/price/v3"
PUMP_COIN = "https://frontend-api-v3.pump.fun/coins/{mint}"

WSOL = "So11111111111111111111111111111111111111112"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
RECONNECT_MAX = 30
TRADE_CACHE_N = 40
PUMPDEV_SILENCE_S = 60
PUMPDEV_TRADE_SUB_CAP = 25
PUMPDEV_TRADE_MONTH_CAP = 50_000
PUMPDEV_TRADE_STOP_AT = 45_000  # leave headroom; stop trade subs, keep launches
USAGE = os.path.join(DATA, "pumpdev_usage.json")
ACCOUNT_PING_S = 20
JUPITER_MIN_GAP_S = 2.1  # keyless 0.5 rps

_B58 = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

os.makedirs(DATA, exist_ok=True)
os.makedirs(os.path.dirname(LOG), exist_ok=True)


def log(m):
    line = f"{iso()} {m}"
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def _load(path, default):
    return read_json(path, default) or default


def _dump(path, obj):
    atomic_write_json(path, obj)


def _secret(name):
    v = os.environ.get(name) or os.environ.get(name.lower()) or ""
    v = v.strip()
    return v or None


def _redact(s):
    if not s:
        return s
    for name in ("PUMPDEV_API_KEY", "HELIUS_API_KEY"):
        k = _secret(name)
        if k and k in s:
            s = s.replace(k, "[redacted]")
    for needle in ("api-key=", "api_key=", "?key=", "&key="):
        i = s.lower().find(needle)
        if i >= 0:
            j = i + len(needle)
            s = s[:j] + "[redacted]"
    return s


def b58decode(s):
    if isinstance(s, bytes):
        s = s.decode()
    n, pad = 0, 0
    for c in s:
        if c == "1" and n == 0:
            pad += 1
            continue
        n = n * 58 + _B58.index(c.encode() if isinstance(c, str) else c)
    h = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * pad + h


def b58encode(buf):
    n = int.from_bytes(buf, "big")
    out = bytearray()
    while n:
        n, r = divmod(n, 58)
        out.append(_B58[r])
    pad = 0
    for x in buf:
        if x == 0:
            pad += 1
        else:
            break
    return ("1" * pad + out[::-1].decode()) if out or pad else "1"


def _ts_of(v):
    if v is None or v is False:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            from common import parse_iso
            return parse_iso(s).timestamp()
        except Exception:
            try:
                v = float(s)
            except ValueError:
                return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v > 1e18:
        v /= 1e9
    elif v > 1e12:
        v /= 1e3
    elif v > 1e10:
        v /= 1e6
    if v < 1e9 or v > time.time() + 3600:
        return None
    return v


def feed_era(ts=None):
    st = _load(STATUS, {})
    go = st.get("go_live_unix")
    if not go:
        return "poll"
    return "live_feed" if (ts if ts is not None else time.time()) >= go else "poll"


def go_live_meta():
    st = _load(STATUS, {})
    return {"go_live_at": st.get("go_live_at"), "go_live_unix": st.get("go_live_unix"),
            "go_live_source": st.get("go_live_source")}


def status_for_state():
    st = _load(STATUS, {})
    return {
        "go_live_at": st.get("go_live_at"),
        "go_live_unix": st.get("go_live_unix"),
        "go_live_source": st.get("go_live_source"),
        "pumpdev": st.get("pumpdev") or {"up": False},
        "portal": st.get("portal") or {"up": False},
        "accounts": st.get("accounts") or {"up": False},
        "jupiter": st.get("jupiter") or {},
        "latency": st.get("latency") or {},
        "fallback": st.get("fallback") or (
            "GeckoTerminal + Jupiter Price v3 when the account feed is down or a mint has no curve/pool account"
        ),
        "updated_at": st.get("updated_at"),
    }


def record_latency(kind, value_s, source=None, mint=None, extra=None):
    if value_s is None:
        return
    try:
        value_s = float(value_s)
    except (TypeError, ValueError):
        return
    row = {"t": iso(), "kind": kind, "value_s": round(value_s, 3), "source": source, "mint": mint}
    if extra:
        row.update(extra)
    try:
        with open(LATLOG, "a") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    i = max(0, min(len(xs) - 1, int(round((p / 100.0) * (len(xs) - 1)))))
    return round(xs[i], 3)


def _summarize_latency():
    kinds = defaultdict(list)
    try:
        if os.path.exists(LATLOG):
            with open(LATLOG) as f:
                lines = f.readlines()[-8000:]
            for line in lines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("value_s") is None:
                    continue
                kinds[r.get("kind") or "unknown"].append(float(r["value_s"]))
        det = os.path.join(DATA, "sniper_detections.jsonl")
        go = (_load(STATUS, {}) or {}).get("go_live_unix")
        if os.path.exists(det):
            with open(det) as f:
                dlines = f.readlines()[-8000:]
            for line in dlines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("latency_s") is None:
                    continue
                if (r.get("source") or "") not in ("pumpdev", "pumpportal"):
                    continue
                # live-feed era only, once go-live is known
                ts = r.get("detected")
                if go and ts and ts < go:
                    continue
                kinds["launch_to_detect"].append(float(r["latency_s"]))
    except OSError:
        pass
    return {k: {"n": len(xs), "median": _pct(xs, 50), "p90": _pct(xs, 90),
                "min": round(min(xs), 3), "max": round(max(xs), 3)}
            for k, xs in kinds.items()}


def backoff_sleep(backoff):
    # 1, 2, 4, ... cap 30s, +/- 25% jitter
    return min(RECONNECT_MAX, backoff) * (0.75 + random.random() * 0.5)


def next_backoff(backoff):
    return min(RECONNECT_MAX, backoff * 2 if backoff >= 2 else 2)


# -------------------- event helpers --------------------

def unwrap(msg):
    if isinstance(msg, bytes):
        try:
            msg = msg.decode("utf-8", "replace")
        except Exception:
            return []
    if isinstance(msg, str):
        s = msg.strip()
        if not s or s.lower() in ("ping", "pong"):
            return []
        try:
            msg = json.loads(s)
        except ValueError:
            return []
    if isinstance(msg, list):
        out = []
        for x in msg:
            out.extend(unwrap(x) if not isinstance(x, dict) else [x])
        return out
    if not isinstance(msg, dict):
        return []
    for k in ("data", "message", "payload", "result"):
        if isinstance(msg.get(k), (dict, list)) and not msg.get("mint") and not msg.get("txType"):
            return unwrap(msg[k])
    return [msg]


def tx_type(ev):
    return str(ev.get("txType") or ev.get("tx_type") or ev.get("type") or ev.get("method") or "").lower()


def is_control_frame(ev):
    if not isinstance(ev, dict):
        return True
    typ = tx_type(ev)
    if typ in ("ping", "pong", "hello", "subscribed", "connected", "connectionstatus",
               "control", "info", "ack", "auth", "subscription_limit", "subscriptionlimit",
               "reconnect_throttled"):
        return True
    if ev.get("event") and isinstance(ev["event"], dict) and ev["event"].get("type") and not ev.get("mint"):
        return True
    return False


def is_create(ev):
    return tx_type(ev) in ("create", "newtoken", "new_token", "launch")


def is_migration(ev):
    return tx_type(ev) in ("migrate", "migration", "complete", "create_pool", "graduated")


def price_sol_from_reserves(quote_raw, token_raw, quote_decimals=9, token_decimals=6, quote_mint=None):
    if quote_mint and quote_mint != WSOL and not str(quote_mint).startswith("So111"):
        return None
    try:
        q, t = float(quote_raw), float(token_raw)
        if t <= 0 or q < 0:
            return None
        px = (q / (10 ** quote_decimals)) / (t / (10 ** token_decimals))
        if 0 < px < 1e6:
            return px
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return None


def price_from_create(ev):
    qmint = ev.get("quoteMint") or ev.get("quote_mint")
    qdec = ev.get("quoteTokenDecimals")
    if qdec is None:
        qdec = 9 if (not qmint or qmint == WSOL) else None
    if qdec is None:
        return None
    vq = ev.get("vQuoteInBondingCurve") if ev.get("vQuoteInBondingCurve") is not None else ev.get("vSolInBondingCurve")
    vt = ev.get("vTokensInBondingCurve")
    # live PumpDev uses raw units (lamports / token raw). Skip if missing.
    if vq is None or vt is None:
        return None
    tdec = 6
    return price_sol_from_reserves(vq, vt, int(qdec), tdec, qmint)


def is_trade(ev):
    return tx_type(ev) in ("buy", "sell", "token_trade", "tokentrade", "trade")


def price_from_trade(ev):
    """SOL per token from a PumpDev trade. None if not SOL-quoted or unresolved."""
    if not isinstance(ev, dict):
        return None
    if ev.get("quoteContextResolved") is False:
        return None
    qmint = ev.get("quoteMint") or ev.get("quote_mint")
    if qmint and qmint != WSOL and not str(qmint).startswith("So111"):
        return None
    tok = ev.get("tokenAmount")
    sol = ev.get("solAmount") if ev.get("solAmount") is not None else ev.get("quoteAmount")
    try:
        if tok is not None and sol is not None and float(tok) != 0:
            px = abs(float(sol) / float(tok))
            if 0 < px < 1e6:
                return px
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    ui_q, ui_b = ev.get("poolEffectiveQuoteReservesUi"), ev.get("poolBaseReservesUi")
    try:
        if ui_q is not None and ui_b and float(ui_b) != 0:
            px = float(ui_q) / float(ui_b)
            if 0 < px < 1e6:
                return px
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    qdec = ev.get("quoteTokenDecimals")
    vq = ev.get("vQuoteInBondingCurve") if ev.get("vQuoteInBondingCurve") is not None else ev.get("vSolInBondingCurve")
    vt = ev.get("vTokensInBondingCurve")
    if vq is not None and vt is not None and qdec is not None:
        return price_sol_from_reserves(vq, vt, int(qdec), 6, qmint)
    return None


def _usage_month():
    return time.strftime("%Y-%m", time.gmtime())


def load_usage():
    u = _load(USAGE, {}) or {}
    month = _usage_month()
    if u.get("month") != month:
        u = {"month": month, "trades": 0, "cap": PUMPDEV_TRADE_MONTH_CAP, "updated_at": iso()}
    u.setdefault("trades", 0)
    u.setdefault("cap", PUMPDEV_TRADE_MONTH_CAP)
    return u


def save_usage(u):
    u["updated_at"] = iso()
    u["cap"] = PUMPDEV_TRADE_MONTH_CAP
    _dump(USAGE, u)
    return u


def note_trade_message():
    """Count one PumpDev trade message against the monthly cap. Returns the usage dict."""
    u = load_usage()
    u["trades"] = int(u.get("trades") or 0) + 1
    save_usage(u)
    n = u["trades"]
    if n in (1, 10, 50, 100) or n % 500 == 0 or n >= PUMPDEV_TRADE_STOP_AT:
        log(f"pumpdev usage: {n}/{PUMPDEV_TRADE_MONTH_CAP} trade msgs this month ({u['month']})"
            + ("; trade subscriptions paused to stay within budget" if n >= PUMPDEV_TRADE_STOP_AT else ""))
    return u


def trade_budget_ok():
    u = load_usage()
    return int(u.get("trades") or 0) < PUMPDEV_TRADE_STOP_AT


def usage_fields():
    u = load_usage()
    return {
        "trades_month": int(u.get("trades") or 0),
        "trades_month_cap": PUMPDEV_TRADE_MONTH_CAP,
        "usage_month": u.get("month"),
        "trade_budget_stopped": not trade_budget_ok(),
        "trade_sub_cap": PUMPDEV_TRADE_SUB_CAP,
    }


# -------------------- on-disk state --------------------

_stop = False
_cache = {}
_launches = {}
_accounts = {}  # mint -> account meta
_schema_logged = set()
_seen_sig = set()  # signature+txType dedupe (bounded)


def _init_state():
    global _cache, _launches, _accounts, _schema_logged
    _cache = _load(CACHE, {})
    _launches = _load(LAUNCHES, {})
    _accounts = _load(ACCOUNTS, {})
    sch = _load(SCHEMA, {})
    _schema_logged = set(sch.keys()) if isinstance(sch, dict) else set()
    # Never lose a prior go-live across a job handover (feed_status starts empty on a new runner).
    st = _status_skeleton()
    if not st.get("go_live_unix"):
        published = _load(os.path.join(BASE, "state.json"), {}) or {}
        go = published.get("feed_go_live_unix") or (published.get("feeds") or {}).get("go_live_unix")
        at = published.get("feed_go_live_at") or (published.get("feeds") or {}).get("go_live_at")
        src = (published.get("feeds") or {}).get("go_live_source")
        if go:
            st["go_live_unix"] = go
            st["go_live_at"] = at
            st["go_live_source"] = src or st.get("go_live_source")
            st["updated_at"] = iso()
            _dump(STATUS, st)
            log(f"feeds: restored go-live at {at} from published state")


def _status_skeleton():
    st = _load(STATUS, {})
    st.setdefault("pumpdev", {"up": False, "events": 0, "launches": 0, "reconnects": 0,
                              "last_error": None, "connected_at": None, "last_event_at": None,
                              "auth": "anonymous", "trades": 0, "trade_subs": [],
                              "trade_sub_cap": PUMPDEV_TRADE_SUB_CAP,
                              "trades_month": 0, "trades_month_cap": PUMPDEV_TRADE_MONTH_CAP,
                              "usage_month": None, "trade_budget_stopped": False})
    st.setdefault("portal", {"up": False, "events": 0, "migrations": 0, "reconnects": 0,
                             "last_error": None, "connected_at": None, "last_event_at": None})
    st.setdefault("accounts", {"up": False, "events": 0, "reconnects": 0, "last_error": None,
                               "connected_at": None, "last_event_at": None, "backend": None,
                               "subscribed": [], "watched_mints": []})
    st.setdefault("jupiter", {"ok": None, "last_error": None, "last_at": None, "calls": 0})
    st.setdefault("fallback",
                  "GeckoTerminal + Jupiter Price v3 when the account feed is down or a mint has no curve/pool account")
    return st


def mark_go_live(source, receipt_ts):
    st = _status_skeleton()
    if not st.get("go_live_unix"):
        st["go_live_unix"] = receipt_ts
        try:
            st["go_live_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(receipt_ts))
        except Exception:
            st["go_live_at"] = iso()
        st["go_live_source"] = source
        log(f"FEED GO-LIVE at {st['go_live_at']} via {source}")
        st["updated_at"] = iso()
        st["latency"] = _summarize_latency()
        _dump(STATUS, st)
    return st


MAX_FEED_WINDOWS = 100


def _ts_unix(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            from datetime import datetime, timezone
            s = v.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def _close_open_window(windows, now_iso, now_ts):
    if not windows or windows[-1].get("to") is not None:
        return
    w = windows[-1]
    w["to"] = now_iso
    fr = _ts_unix(w.get("from"))
    if fr is not None:
        w["duration_s"] = round(max(0.0, now_ts - fr), 1)


def _summarize_windows(sec, now_ts=None):
    now_ts = now_ts if now_ts is not None else time.time()
    up = down = 0.0
    for w in (sec.get("windows") or []):
        fr = _ts_unix(w.get("from"))
        to = _ts_unix(w.get("to")) if w.get("to") else now_ts
        if fr is None or to is None:
            continue
        dur = max(0.0, to - fr)
        if w.get("state") == "connected":
            up += dur
        else:
            down += dur
    total = up + down
    sec["connected_s"] = round(up, 1)
    sec["disconnected_s"] = round(down, 1)
    sec["uptime_pct"] = round(100.0 * up / total, 2) if total > 0 else None


def _record_up_change(sec, was, now_up, reason=None):
    """Append connected/disconnected windows when a feed's up/ok flag changes."""
    windows = sec.setdefault("windows", [])
    now_ts = time.time()
    now_iso = iso()
    now_up = bool(now_up)
    if not windows:
        rec = {"state": "connected" if now_up else "disconnected", "from": now_iso, "to": None}
        if not now_up and reason:
            rec["reason"] = _redact(str(reason))[:160]
        windows.append(rec)
        _summarize_windows(sec, now_ts)
        return
    last = windows[-1]
    last_up = last.get("state") == "connected"
    if last.get("to") is None and last_up == now_up:
        _summarize_windows(sec, now_ts)
        return
    _close_open_window(windows, now_iso, now_ts)
    rec = {"state": "connected" if now_up else "disconnected", "from": now_iso, "to": None}
    if not now_up and reason:
        rec["reason"] = _redact(str(reason))[:160]
    windows.append(rec)
    if len(windows) > MAX_FEED_WINDOWS:
        del windows[:-MAX_FEED_WINDOWS]
    _summarize_windows(sec, now_ts)


def mark_startup_gap():
    """Close any open window from a previous process and start a short disconnected gap."""
    st = _status_skeleton()
    now_iso, now_ts = iso(), time.time()
    changed = False
    for name in ("pumpdev", "portal", "accounts", "jupiter"):
        sec = st.setdefault(name, {})
        windows = sec.setdefault("windows", [])
        if windows and windows[-1].get("to") is None:
            _close_open_window(windows, now_iso, now_ts)
            windows.append({"state": "disconnected", "from": now_iso, "to": None,
                            "reason": "process start"})
            if name == "jupiter":
                sec["ok"] = False
            else:
                sec["up"] = False
            _summarize_windows(sec, now_ts)
            changed = True
        elif windows:
            _summarize_windows(sec, now_ts)
    if changed:
        st["updated_at"] = now_iso
        _dump(STATUS, st)
    return st


def feeds_up_now():
    st = _load(STATUS, {}) or {}
    return {
        "pumpdev": bool((st.get("pumpdev") or {}).get("up")),
        "portal": bool((st.get("portal") or {}).get("up")),
        "accounts": bool((st.get("accounts") or {}).get("up")),
        "jupiter": bool((st.get("jupiter") or {}).get("ok")),
        "at": iso(),
    }


def patch_status(section, **kw):
    st = _status_skeleton()
    if section:
        sec = st.setdefault(section, {})
        prev = sec.get("ok") if section == "jupiter" else sec.get("up")
        sec.update(kw)
        if "up" in kw or "ok" in kw:
            now_up = sec.get("ok") if section == "jupiter" else sec.get("up")
            reason = kw.get("last_error") if now_up is False else None
            _record_up_change(sec, prev, bool(now_up), reason=reason)
        else:
            _summarize_windows(sec)
    st["latency"] = _summarize_latency()
    st["updated_at"] = iso()
    _dump(STATUS, st)
    return st


def note_schema(kind, ev):
    if not isinstance(ev, dict) or kind in _schema_logged:
        return
    _schema_logged.add(kind)
    sch = _load(SCHEMA, {})
    sch[kind] = {"keys": sorted(ev.keys()), "at": iso(),
                 "sample_types": {k: type(ev[k]).__name__ for k in ev}}
    _dump(SCHEMA, sch)
    log(f"schema {kind}: {sorted(ev.keys())}")


def _touch_launch(mint, ev, source, receipt_ts, kind):
    if not mint:
        return
    created = _ts_of(ev.get("created_timestamp") or ev.get("createdTimestamp")
                     or ev.get("created_at") or ev.get("created") or ev.get("timestamp")
                     or ev.get("blockTime") or ev.get("block_time") or ev.get("ts"))
    row = _launches.get(mint) or {}
    if not row.get("receipt_ts") or receipt_ts < row["receipt_ts"]:
        row["receipt_ts"] = receipt_ts
        row["detected"] = receipt_ts
        row["source"] = source
    if created and not row.get("created_ts"):
        row["created_ts"] = created
    row.update({
        "mint": mint,
        "symbol": ev.get("symbol") or ev.get("ticker") or row.get("symbol"),
        "name": ev.get("name") or row.get("name"),
        "creator": ev.get("traderPublicKey") or ev.get("creator") or row.get("creator"),
        "bondingCurveKey": ev.get("bondingCurveKey") or row.get("bondingCurveKey"),
        "pool": ev.get("canonicalPool") or (ev.get("pool") if ev.get("pool") not in ("pump-amm", "bonk", "pump") else None) or row.get("pool"),
        "quoteMint": ev.get("quoteMint") or ev.get("pairQuoteMint") or row.get("quoteMint"),
        "quoteTokenDecimals": ev.get("quoteTokenDecimals") if ev.get("quoteTokenDecimals") is not None else row.get("quoteTokenDecimals"),
        "tokenProgram": ev.get("tokenProgram") or row.get("tokenProgram"),
        "marketCapSol": ev.get("marketCapSol") or row.get("marketCapSol"),
        # G1: dev's initial buy on the create event (SOL and tokens), kept from the first create print
        "dev_initial_buy_sol": row.get("dev_initial_buy_sol") if row.get("dev_initial_buy_sol") is not None else (
            ev.get("solAmount") if kind in ("create", "new_token", "newtoken", "token_create") else None),
        "dev_initial_buy_tokens": row.get("dev_initial_buy_tokens") if row.get("dev_initial_buy_tokens") is not None else (
            ev.get("initialBuy") if kind in ("create", "new_token", "newtoken", "token_create") else None),
        "creator": row.get("creator") or ev.get("traderPublicKey") or ev.get("creator"),
        "kind": kind,
        "last_kind": kind,
        "updated_at": iso(),
    })
    if kind in ("migration", "complete", "create_pool", "migrate"):
        row["complete"] = True
        row["migrated_at"] = row.get("migrated_at") or receipt_ts
        if ev.get("canonicalPool") or (isinstance(ev.get("pool"), str) and len(ev.get("pool") or "") > 20):
            row["pool"] = ev.get("canonicalPool") or ev.get("pool")
    _launches[mint] = row
    cut = time.time() - 2 * 3600
    for m in [m for m, r in _launches.items() if (r.get("receipt_ts") or 0) < cut]:
        _launches.pop(m, None)
    _dump(LAUNCHES, _launches)
    # keep account map in sync
    acc = _accounts.get(mint) or {"mint": mint}
    if row.get("bondingCurveKey"):
        acc["bonding_curve"] = row["bondingCurveKey"]
    if row.get("pool"):
        acc["pool"] = row["pool"]
    if row.get("quoteMint"):
        acc["quote_mint"] = row["quoteMint"]
    if row.get("quoteTokenDecimals") is not None:
        acc["quote_decimals"] = row["quoteTokenDecimals"]
    if row.get("complete"):
        acc["complete"] = True
    acc["updated_at"] = iso()
    _accounts[mint] = acc
    _dump(ACCOUNTS, _accounts)
    if created and row.get("receipt_ts"):
        record_latency("launch_to_detect", row["receipt_ts"] - created, source=source, mint=mint)
    event_ts = created or _ts_of(ev.get("timestamp") or ev.get("blockTime"))
    if event_ts:
        record_latency("event_to_receipt", receipt_ts - event_ts, source=source, mint=mint,
                       extra={"kind_event": kind})


def remember_price(mint, price_sol, source, receipt_ts, *, pair=None, liq_sol=None,
                   mcap_sol=None, slot=None, extra=None):
    if not mint or not price_sol:
        return
    trade = {"ts": receipt_ts, "receipt_ts": receipt_ts, "mint": mint, "pair": pair,
             "price_sol": price_sol, "source": source, "liq_sol": liq_sol,
             "mcap_sol": mcap_sol, "slot": slot}
    if extra:
        trade.update(extra)
    rec = _cache.get(mint) or {"trades": []}
    rec["last_price_sol"] = price_sol
    rec["price_sol"] = price_sol
    rec["ts"] = receipt_ts
    rec["receipt_ts"] = receipt_ts
    rec["source"] = source
    rec["pair"] = pair or rec.get("pair")
    rec["liq_sol"] = liq_sol if liq_sol is not None else rec.get("liq_sol")
    rec["mcap_sol"] = mcap_sol if mcap_sol is not None else rec.get("mcap_sol")
    rec.setdefault("trades", [])
    rec["trades"] = (rec["trades"] + [trade])[-TRADE_CACHE_N:]
    _cache[mint] = rec
    if pair:
        _cache[pair] = rec
    if len(_cache) > 400:
        cut = time.time() - 3600
        keep = {k: v for k, v in _cache.items() if (v.get("ts") or 0) >= cut}
        _cache.clear()
        _cache.update(keep)
    _dump(CACHE, _cache)
    # Don't write Jupiter snapshots into the official trade tape used for 2s fills;
    # those are backup marks only. Account-reserve updates are real prints.
    if source and source.startswith("jupiter"):
        return
    try:
        with open(TRADES, "a") as f:
            f.write(json.dumps(trade, separators=(",", ":"), default=str) + "\n")
    except OSError:
        pass


def seen_event(ev):
    sig = ev.get("signature")
    typ = tx_type(ev)
    if not sig:
        return False
    key = f"{sig}:{typ}"
    if key in _seen_sig:
        return True
    _seen_sig.add(key)
    if len(_seen_sig) > 20000:
        # drop an arbitrary half
        for i, k in enumerate(list(_seen_sig)):
            if i % 2 == 0:
                _seen_sig.discard(k)
    return False


# -------------------- watch list (open + pending only) --------------------

def iter_open_and_pending():
    rows = []
    st = _load(os.path.join(BASE, "state.json"), {}) or {}
    for p in st.get("open_positions") or []:
        rows.append({"mint": p.get("mint"), "pair": p.get("pair_address") or p.get("pair"),
                     "reason": "main_open", "symbol": p.get("symbol")})
    for p in st.get("pending_fills") or []:
        rows.append({"mint": p.get("mint"), "pair": p.get("pair_address") or p.get("pair"),
                     "reason": "main_pending", "symbol": p.get("symbol")})
    lab = _load(os.path.join(DATA, "lab_state.json"), {}) or st.get("lab") or {}
    for name, sl in (lab.get("sleeves") or {}).items():
        for p in sl.get("positions") or []:
            rows.append({"mint": p.get("mint"), "pair": p.get("pair") or p.get("pair_address"),
                         "reason": f"lab_open:{name}", "symbol": p.get("symbol")})
        for p in sl.get("pending") or []:
            rows.append({"mint": p.get("mint"), "pair": p.get("pair") or p.get("pair_address"),
                         "reason": f"lab_pending:{name}", "symbol": p.get("symbol")})
    # unique, first reason wins
    seen, out = set(), []
    for r in rows:
        m = r.get("mint")
        if not m or m in seen:
            continue
        seen.add(m)
        out.append(r)
    return out


# -------------------- HTTP (Helius if keyed, else public; Jupiter backup) --------------------

_http_rpc_id = 0
_last_jup = 0.0


def _rpc_urls():
    key = _secret("HELIUS_API_KEY")
    if key:
        return f"{HELIUS_HTTP_HOST}/?api-key={key}", "helius"
    return PUBLIC_HTTP, "public"


def rpc(method, params, timeout=12):
    global _http_rpc_id
    import requests
    url, backend = _rpc_urls()
    _http_rpc_id += 1
    body = {"jsonrpc": "2.0", "id": _http_rpc_id, "method": method, "params": params}
    try:
        r = requests.post(url, json=body, timeout=timeout)
    except Exception as e:
        log(f"rpc {method} failed ({backend}): {_redact(str(e))[:160]}")
        return None, backend
    if r.status_code == 429:
        ra = r.headers.get("Retry-After")
        log(f"rpc 429 ({backend}) Retry-After={ra}")
        return {"_status": 429, "retry_after": ra}, backend
    if r.status_code != 200:
        log(f"rpc {method} HTTP {r.status_code} ({backend})")
        return None, backend
    try:
        return r.json(), backend
    except ValueError:
        return None, backend


def get_account(pubkey, commitment="processed"):
    if not pubkey:
        return None
    js, _ = rpc("getAccountInfo", [pubkey, {"encoding": "base64", "commitment": commitment}])
    if not js or js.get("_status") == 429:
        return None
    val = ((js.get("result") or {}).get("value")) if isinstance(js, dict) else None
    if not val or not val.get("data"):
        return None
    raw = val["data"][0] if isinstance(val["data"], list) else val["data"]
    try:
        import base64
        return base64.b64decode(raw), val.get("owner")
    except Exception:
        return None


def decode_bonding_curve(data):
    """pump.fun BondingCurve: disc(8) + 5 u64 + complete u8 + optional creator."""
    if not data or len(data) < 49:
        return None
    vt, vs, rt, rs, supply = struct.unpack_from("<5Q", data, 8)
    complete = bool(data[48])
    return {"virtual_token": vt, "virtual_sol": vs, "real_token": rt, "real_sol": rs,
            "supply": supply, "complete": complete, "kind": "curve"}


def decode_token_account(data):
    """SPL / Token-2022 account: amount u64 at offset 64; mint at 0, owner at 32."""
    if not data or len(data) < 72:
        return None
    mint = b58encode(data[0:32])
    owner = b58encode(data[32:64])
    amount = struct.unpack_from("<Q", data, 64)[0]
    return {"mint": mint, "owner": owner, "amount": amount, "kind": "token"}


def decode_mint_decimals(data):
    # SPL mint: decimals at offset 44
    if not data or len(data) < 45:
        return None
    return int(data[44])


def decode_pumpswap_pool(data):
    """PumpSwap Pool: disc(8) + bump u8 + index u16 + 6 pubkeys starting at creator."""
    if not data or len(data) < 203:
        return None
    # offset 8: bump u8, 9: index u16, 11: creator, 43: base_mint, 75: quote_mint,
    # 107: lp_mint, 139: pool_base_token_account, 171: pool_quote_token_account
    if len(data) < 203:
        return None
    return {
        "creator": b58encode(data[11:43]),
        "base_mint": b58encode(data[43:75]),
        "quote_mint": b58encode(data[75:107]),
        "lp_mint": b58encode(data[107:139]),
        "base_vault": b58encode(data[139:171]),
        "quote_vault": b58encode(data[171:203]),
        "kind": "pumpswap",
    }


def fetch_pump_coin(mint):
    """One-shot pump.fun metadata (bonding_curve / pool) when we missed the live create."""
    import requests
    try:
        r = requests.get(PUMP_COIN.format(mint=mint), timeout=8)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception as e:
        log(f"pump.fun coin lookup failed: {str(e)[:120]}")
        return None


def resolve_accounts_for_mint(mint, pair=None):
    """Ensure we know which accounts to subscribe for this mint. No price invented."""
    acc = _accounts.get(mint) or {"mint": mint}
    launch = _launches.get(mint) or {}
    if launch.get("bondingCurveKey"):
        acc["bonding_curve"] = acc.get("bonding_curve") or launch["bondingCurveKey"]
    if launch.get("pool"):
        acc["pool"] = acc.get("pool") or launch["pool"]
    if launch.get("quoteMint"):
        acc["quote_mint"] = acc.get("quote_mint") or launch["quoteMint"]
    if launch.get("complete"):
        acc["complete"] = True
    # recorded pump.fun fields
    pc = (_load(os.path.join(DATA, "pump_coins.json"), {}) or {}).get(mint) or {}
    if pc.get("bonding_curve") or pc.get("associated_bonding_curve"):
        acc["bonding_curve"] = acc.get("bonding_curve") or pc.get("associated_bonding_curve") or pc.get("bonding_curve")
    if pc.get("pump_swap_pool") or pc.get("pool_address"):
        acc["pool"] = acc.get("pool") or pc.get("pump_swap_pool") or pc.get("pool_address")
    if pc.get("complete"):
        acc["complete"] = True
    if pair and len(str(pair)) > 30 and not acc.get("pool") and acc.get("complete"):
        acc["pool"] = pair
    # if still missing, one pump.fun lookup (cached via _accounts)
    if not acc.get("bonding_curve") and not acc.get("pool") and not acc.get("lookup_tried"):
        acc["lookup_tried"] = True
        js = fetch_pump_coin(mint)
        if isinstance(js, dict):
            acc["bonding_curve"] = js.get("associated_bonding_curve") or js.get("bonding_curve") or acc.get("bonding_curve")
            acc["pool"] = js.get("pump_swap_pool") or js.get("pool_address") or acc.get("pool")
            if js.get("complete"):
                acc["complete"] = True
            if js.get("created_timestamp") and mint in _launches and not _launches[mint].get("created_ts"):
                ts = _ts_of(js["created_timestamp"])
                if ts:
                    _launches[mint]["created_ts"] = ts
                    _dump(LAUNCHES, _launches)
                    if _launches[mint].get("receipt_ts"):
                        record_latency("launch_to_detect", _launches[mint]["receipt_ts"] - ts,
                                       source=_launches[mint].get("source"), mint=mint)
    # parse pool -> vaults
    if acc.get("pool") and not (acc.get("base_vault") and acc.get("quote_vault")):
        got = get_account(acc["pool"])
        if got:
            data, owner = got
            parsed = decode_pumpswap_pool(data)
            if parsed and parsed.get("base_vault"):
                acc["base_vault"] = parsed["base_vault"]
                acc["quote_vault"] = parsed["quote_vault"]
                acc["quote_mint"] = acc.get("quote_mint") or parsed.get("quote_mint")
                acc["complete"] = True
    # token decimals (once)
    if acc.get("token_decimals") is None:
        got = get_account(mint)
        if got:
            dec = decode_mint_decimals(got[0])
            if dec is not None:
                acc["token_decimals"] = dec
    acc.setdefault("token_decimals", 6)
    acc.setdefault("quote_decimals", 9 if (acc.get("quote_mint") in (None, WSOL) or str(acc.get("quote_mint") or "").startswith("So111")) else 6)
    acc["updated_at"] = iso()
    _accounts[mint] = acc
    _dump(ACCOUNTS, _accounts)
    return acc


def accounts_to_subscribe(acc):
    """Pubkeys we may accountSubscribe, plus a role tag."""
    out = []
    if acc.get("complete") and acc.get("base_vault") and acc.get("quote_vault"):
        out.append((acc["base_vault"], "base_vault"))
        out.append((acc["quote_vault"], "quote_vault"))
        return out
    if acc.get("bonding_curve"):
        out.append((acc["bonding_curve"], "bonding_curve"))
    return out


def snapshot_account_price(mint, acc, receipt_ts, source_tag="account"):
    """One-off HTTP reserve read so stops aren't missed across a reconnect. Never invents."""
    qmint = acc.get("quote_mint") or WSOL
    tdec = int(acc.get("token_decimals") or 6)
    qdec = int(acc.get("quote_decimals") or 9)
    if acc.get("complete") and acc.get("base_vault") and acc.get("quote_vault"):
        b, q = get_account(acc["base_vault"]), get_account(acc["quote_vault"])
        if not b or not q:
            return None
        bd, qd = decode_token_account(b[0]), decode_token_account(q[0])
        if not bd or not qd:
            return None
        acc["base_raw"] = bd["amount"]
        acc["quote_raw"] = qd["amount"]
        px = price_sol_from_reserves(qd["amount"], bd["amount"], qdec, tdec, qmint)
        liq = (qd["amount"] / (10 ** qdec)) if qmint == WSOL or str(qmint).startswith("So111") else None
        if px:
            remember_price(mint, px, source_tag, receipt_ts, pair=acc.get("pool"), liq_sol=liq)
            acc["price_sol"] = px
            _accounts[mint] = acc
            _dump(ACCOUNTS, _accounts)
        return px
    if acc.get("bonding_curve"):
        got = get_account(acc["bonding_curve"])
        if not got:
            return None
        d = decode_bonding_curve(got[0])
        if not d:
            return None
        acc["base_raw"] = d["virtual_token"]
        acc["quote_raw"] = d["virtual_sol"]
        if d.get("complete"):
            acc["complete"] = True
        px = price_sol_from_reserves(d["virtual_sol"], d["virtual_token"], qdec, tdec, qmint)
        liq = (d["virtual_sol"] / (10 ** qdec)) if qmint == WSOL or not qmint or str(qmint).startswith("So111") else None
        if px:
            remember_price(mint, px, source_tag, receipt_ts, liq_sol=liq)
            acc["price_sol"] = px
            _accounts[mint] = acc
            _dump(ACCOUNTS, _accounts)
        return px
    return None


def jupiter_snapshot(mints):
    """Backup USD prices (keyless 0.5 rps). Convert to SOL via Jupiter's own SOL tick if present."""
    global _last_jup
    mints = [m for m in mints if m]
    if not mints:
        return {}
    now = time.time()
    wait = JUPITER_MIN_GAP_S - (now - _last_jup)
    if wait > 0:
        time.sleep(wait)
    import requests
    out = {}
    # 50 ids per request
    for i in range(0, len(mints), 50):
        chunk = mints[i:i + 50]
        ids = ",".join(chunk + ([WSOL] if WSOL not in chunk else []))
        try:
            _last_jup = time.time()
            r = requests.get(JUPITER_V3, params={"ids": ids}, timeout=10)
            patch_status("jupiter", last_at=iso(), calls=(_status_skeleton().get("jupiter") or {}).get("calls", 0) + 1)
            if r.status_code != 200:
                patch_status("jupiter", ok=False, last_error=f"HTTP {r.status_code}")
                log(f"jupiter v3 HTTP {r.status_code}")
                continue
            js = r.json() or {}
            sol_usd = None
            row = js.get(WSOL) or {}
            if row.get("usdPrice"):
                sol_usd = float(row["usdPrice"])
            if not sol_usd:
                continue
            for m in chunk:
                rec = js.get(m) or {}
                usd = rec.get("usdPrice")
                if usd is None:
                    continue
                px = float(usd) / sol_usd
                if 0 < px < 1e6:
                    out[m] = px
                    remember_price(m, px, "jupiter", time.time(),
                                   extra={"usd_price": usd, "sol_usd": sol_usd,
                                          "block_id": rec.get("blockId")})
            patch_status("jupiter", ok=True, last_error=None)
        except Exception as e:
            patch_status("jupiter", ok=False, last_error=str(e)[:160])
            log(f"jupiter v3 failed: {str(e)[:160]}")
    return out


def apply_account_data(pubkey, role, mint, data, owner, receipt_ts, slot=None):
    acc = _accounts.get(mint) or {"mint": mint}
    qmint = acc.get("quote_mint") or WSOL
    tdec = int(acc.get("token_decimals") or 6)
    qdec = int(acc.get("quote_decimals") or 9)
    px = None
    liq = None
    if role == "bonding_curve":
        d = decode_bonding_curve(data)
        if not d:
            return
        acc["base_raw"] = d["virtual_token"]
        acc["quote_raw"] = d["virtual_sol"]
        if d.get("complete"):
            acc["complete"] = True
        px = price_sol_from_reserves(d["virtual_sol"], d["virtual_token"], qdec, tdec, qmint)
        if qmint == WSOL or not qmint or str(qmint).startswith("So111"):
            liq = d["virtual_sol"] / (10 ** qdec)
    elif role in ("base_vault", "quote_vault"):
        d = decode_token_account(data)
        if not d:
            return
        if role == "base_vault":
            acc["base_raw"] = d["amount"]
        else:
            acc["quote_raw"] = d["amount"]
        if acc.get("base_raw") is not None and acc.get("quote_raw") is not None:
            px = price_sol_from_reserves(acc["quote_raw"], acc["base_raw"], qdec, tdec, qmint)
            if qmint == WSOL or not qmint or str(qmint).startswith("So111"):
                liq = acc["quote_raw"] / (10 ** qdec)
    else:
        return
    acc["updated_at"] = iso()
    if px:
        acc["price_sol"] = px
        remember_price(mint, px, "account", receipt_ts, pair=acc.get("pool"), liq_sol=liq, slot=slot)
    _accounts[mint] = acc
    _dump(ACCOUNTS, _accounts)


# -------------------- websocket loops --------------------

async def _connect(url, **kw):
    import websockets
    return await websockets.connect(
        url, ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 22,
        open_timeout=20, **kw,
    )


async def pumpdev_loop():
    backoff = 1
    while not _stop:
        ws = None
        try:
            key = _secret("PUMPDEV_API_KEY")
            log("pumpdev: connecting (keyless)" if not key else "pumpdev: connecting (API key present, not logged)")
            ws = await _connect(PUMPDEV_URL)
            # Do not reset backoff here: a successful TCP connect can still fail auth.
            authed = False  # True only when status=ok (keyed tier). "free"/"error" stay on this socket keyless.
            auth_status, auth_reason = None, None
            if key:
                await ws.send(json.dumps({"method": "auth", "key": key}))
                deadline = time.time() + 15
                while time.time() < deadline and auth_status is None:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.2, deadline - time.time()))
                    except asyncio.TimeoutError:
                        break
                    for ev in unwrap(raw):
                        typ = str(ev.get("type") or ev.get("event") or "").lower()
                        if typ in ("connected", "connectionstatus"):
                            continue
                        if typ != "auth":
                            note_schema("pumpdev_" + (typ or "frame"), ev)
                            continue
                        # Never persist raw auth frames (could include a key if echoed).
                        auth_status = str(ev.get("status") or "").lower() or "unknown"
                        auth_reason = ev.get("reason") or ev.get("code") or ev.get("message")
                        if isinstance(auth_reason, str):
                            auth_reason = _redact(auth_reason)[:160]
                        break
                if auth_status in ("ok", "success", "authenticated"):
                    authed = True
                    log("pumpdev: authenticated (keyed free-plan limits)")
                elif auth_status == "free":
                    log(f"pumpdev: key not applied (status=free reason={auth_reason}); continuing keyless, launches only")
                elif auth_status == "error":
                    # e.g. connection_limit — stay on this socket (previous/keyless tier is kept)
                    log(f"pumpdev: auth error reason={auth_reason}; staying connected keyless, not reconnect-storming")
                elif auth_status is None:
                    log("pumpdev: no auth ack within 15s; continuing keyless on this connection")
                else:
                    log(f"pumpdev: unexpected auth status={auth_status} reason={auth_reason}; continuing keyless")
            await ws.send(json.dumps({"method": "subscribeNewToken"}))
            backoff = 1
            # reuse 'key' for trade-sub eligibility only when authed
            trade_key_ok = bool(key and authed)
            current_trades = set()
            last_trade_sync = 0.0
            budget_logged = False

            async def sync_trade_subs():
                nonlocal current_trades, last_trade_sync, budget_logged
                last_trade_sync = time.time()
                if not trade_key_ok:
                    return
                want = []
                if trade_budget_ok():
                    want = [r["mint"] for r in iter_open_and_pending() if r.get("mint")][:PUMPDEV_TRADE_SUB_CAP]
                elif not budget_logged:
                    log("pumpdev: monthly trade budget reached; unsubscribing token trades, launches continue")
                    budget_logged = True
                want_set = set(want)
                drop = list(current_trades - want_set)
                add = list(want_set - current_trades)
                # stay well under 40 control messages / 10 s
                if drop:
                    await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": drop}))
                if add:
                    await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": add}))
                current_trades = want_set
                patch_status("pumpdev", up=True, trade_subs=list(current_trades),
                             **usage_fields())

            patch_status("pumpdev", up=True, connected_at=iso(),
                         last_error=(None if authed or not key else f"auth status={auth_status} reason={auth_reason}"),
                         auth=("key" if authed else ("free" if auth_status == "free" else "anonymous")),
                         auth_status=auth_status, auth_reason=auth_reason, **usage_fields())
            log("pumpdev: subscribed subscribeNewToken (unmetered)"
                + ("; token trades only for open/pending, cap 25, 50k/month" if trade_key_ok
                   else "; no token trades (keyed auth not applied)"))
            if trade_key_ok:
                await sync_trade_subs()
            last_msg = time.time()
            last_auth_try = time.time()

            def apply_auth_frame(ev):
                """Apply a PumpDev auth ack or mid-connection tier change. Never logs the key."""
                nonlocal authed, trade_key_ok, auth_status, auth_reason
                auth_status = str(ev.get("status") or "").lower() or "unknown"
                auth_reason = ev.get("reason") or ev.get("code") or ev.get("message")
                if isinstance(auth_reason, str):
                    auth_reason = _redact(auth_reason)[:160]
                if auth_status in ("ok", "success", "authenticated"):
                    if not authed:
                        log("pumpdev: authenticated (keyed free-plan limits)")
                    authed = True
                    trade_key_ok = True
                elif auth_status == "free":
                    authed = False
                    trade_key_ok = False
                    log(f"pumpdev: key not applied (status=free reason={auth_reason}); launches only")
                elif auth_status == "error":
                    # keep whatever tier we already have; retry later on this same socket
                    log(f"pumpdev: auth error reason={auth_reason}; will retry on this connection")
                patch_status("pumpdev", up=True,
                             last_error=(None if authed else f"auth status={auth_status} reason={auth_reason}"),
                             auth=("key" if authed else ("free" if auth_status == "free" else "anonymous")),
                             auth_status=auth_status, auth_reason=auth_reason, **usage_fields())

            while not _stop:
                timeout = max(3, min(5, PUMPDEV_SILENCE_S - (time.time() - last_msg)))
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                except asyncio.TimeoutError:
                    if time.time() - last_msg > PUMPDEV_SILENCE_S:
                        log(f"pumpdev: silence >{PUMPDEV_SILENCE_S}s, reconnecting")
                        break
                    if key and not trade_key_ok and time.time() - last_auth_try >= 45:
                        last_auth_try = time.time()
                        await ws.send(json.dumps({"method": "auth", "key": key}))
                        log("pumpdev: retrying auth on the same connection")
                    if trade_key_ok:
                        await sync_trade_subs()
                    continue
                last_msg = time.time()
                receipt = last_msg
                for ev in unwrap(raw):
                    typ = tx_type(ev)
                    if str(ev.get("type") or "").lower() == "auth":
                        apply_auth_frame(ev)
                        if trade_key_ok:
                            await sync_trade_subs()
                        continue
                    if typ in ("subscription_limit", "subscriptionlimit") or ev.get("type") == "SUBSCRIPTION_LIMIT":
                        note_schema("pumpdev_sub_limit", ev)
                        acked = ev.get("subscribed") or ev.get("keys") or ev.get("mints") or []
                        if isinstance(acked, list) and acked:
                            current_trades = set(acked)
                            log(f"pumpdev: subscription clamped to {len(current_trades)} keys")
                            patch_status("pumpdev", trade_subs=list(current_trades), **usage_fields())
                        continue
                    if is_control_frame(ev):
                        note_schema("pumpdev_control_" + (typ or "unknown"), ev)
                        continue
                    mint = ev.get("mint")
                    if is_trade(ev):
                        note_schema("pumpdev_trade", ev)
                        u = note_trade_message()
                        if seen_event(ev):
                            patch_status("pumpdev", up=True, last_event_at=iso(), **usage_fields())
                            continue
                        px = price_from_trade(ev)
                        if px:
                            liq = None
                            if ev.get("poolEffectiveQuoteReservesUi") is not None:
                                try:
                                    liq = float(ev["poolEffectiveQuoteReservesUi"])
                                except (TypeError, ValueError):
                                    liq = None
                            remember_price(mint, px, "pumpdev", receipt,
                                           pair=ev.get("canonicalPool") or ev.get("pool"),
                                           liq_sol=liq, mcap_sol=ev.get("marketCapSol"),
                                           extra={"signature": ev.get("signature"), "side": typ})
                            mark_go_live("pumpdev", receipt)
                        st = _status_skeleton()
                        n = (st.get("pumpdev") or {}).get("trades") or 0
                        e = (st.get("pumpdev") or {}).get("events") or 0
                        patch_status("pumpdev", up=True, last_event_at=iso(), trades=n + 1, events=e + 1,
                                     trade_subs=list(current_trades), **usage_fields())
                        if not trade_budget_ok() and current_trades:
                            await sync_trade_subs()
                        continue
                    if seen_event(ev):
                        continue
                    if is_create(ev):
                        note_schema("pumpdev_create", ev)
                        _touch_launch(mint, ev, "pumpdev", receipt, "new_token")
                        mark_go_live("pumpdev", receipt)
                        px = price_from_create(ev)
                        if px:
                            remember_price(mint, px, "pumpdev_create", receipt,
                                           liq_sol=(float(ev["vSolInBondingCurve"]) / 1e9
                                                    if ev.get("vSolInBondingCurve") and ev.get("quoteMint") in (None, WSOL)
                                                    else None),
                                           mcap_sol=ev.get("marketCapSol"))
                        st = _status_skeleton()
                        n = (st.get("pumpdev") or {}).get("launches") or 0
                        e = (st.get("pumpdev") or {}).get("events") or 0
                        patch_status("pumpdev", up=True, last_event_at=iso(), launches=n + 1, events=e + 1,
                                     **usage_fields())
                    elif is_migration(ev):
                        note_schema("pumpdev_migration", ev)
                        _touch_launch(mint, ev, "pumpdev", receipt, typ or "migration")
                        mark_go_live("pumpdev", receipt)
                        st = _status_skeleton()
                        e = (st.get("pumpdev") or {}).get("events") or 0
                        patch_status("pumpdev", up=True, last_event_at=iso(), events=e + 1, **usage_fields())
                    else:
                        note_schema("pumpdev_other_" + (typ or "unknown"), ev)
                if trade_key_ok and time.time() - last_trade_sync >= 4:
                    await sync_trade_subs()
            patch_status("pumpdev", up=False, last_error="socket closed")
        except asyncio.CancelledError:
            patch_status("pumpdev", up=False, last_error="cancelled")
            raise
        except Exception as e:
            st = _status_skeleton()
            rec = (st.get("pumpdev") or {}).get("reconnects") or 0
            err = _redact(str(e))[:200]
            # honour Retry-After if the exception text/handler carried it
            ra = None
            if "RECONNECT_THROTTLED" in str(e) or "429" in str(e):
                log(f"pumpdev: throttled/429: {err}")
            patch_status("pumpdev", up=False, reconnects=rec + 1, last_error=err)
            log("pumpdev: " + err + " | " + _redact(traceback.format_exc().replace("\n", " | ")[:300]))
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass
        if _stop:
            break
        sl = backoff_sleep(backoff)
        log(f"pumpdev: reconnect in {sl:.1f}s")
        await asyncio.sleep(sl)
        backoff = next_backoff(backoff)


async def portal_loop():
    backoff = 1
    while not _stop:
        ws = None
        try:
            log(f"pumpportal: connecting (migration only)")
            ws = await _connect(PORTAL_URL)
            backoff = 1
            await ws.send(json.dumps({"method": "subscribeMigration"}))
            patch_status("portal", up=True, connected_at=iso(), last_error=None)
            log("pumpportal: subscribed subscribeMigration only (no new-token, no trades)")
            while not _stop:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=45)
                except asyncio.TimeoutError:
                    # migrations are sparse; keep the socket, rely on ws pings
                    continue
                receipt = time.time()
                for ev in unwrap(raw):
                    if is_control_frame(ev):
                        note_schema("pumpportal_control_" + (tx_type(ev) or "unknown"), ev)
                        continue
                    if seen_event(ev):
                        # already had this from PumpDev (same signature+txType) or a repeat
                        st = _status_skeleton()
                        e = (st.get("portal") or {}).get("events") or 0
                        patch_status("portal", up=True, last_event_at=iso(), events=e + 1)
                        continue
                    mint = ev.get("mint")
                    if is_migration(ev) or ev.get("mint"):
                        note_schema("pumpportal_migration", ev)
                        _touch_launch(mint, ev, "pumpportal", receipt, tx_type(ev) or "migration")
                        mark_go_live("pumpportal", receipt)
                        st = _status_skeleton()
                        n = (st.get("portal") or {}).get("migrations") or 0
                        e = (st.get("portal") or {}).get("events") or 0
                        patch_status("portal", up=True, last_event_at=iso(), migrations=n + 1, events=e + 1)
                    else:
                        note_schema("pumpportal_other_" + (tx_type(ev) or "unknown"), ev)
            patch_status("portal", up=False, last_error="socket closed")
        except asyncio.CancelledError:
            patch_status("portal", up=False, last_error="cancelled")
            raise
        except Exception as e:
            st = _status_skeleton()
            rec = (st.get("portal") or {}).get("reconnects") or 0
            err = _redact(str(e))[:200]
            patch_status("portal", up=False, reconnects=rec + 1, last_error=err)
            log("pumpportal: " + err + " | " + _redact(traceback.format_exc().replace("\n", " | ")[:300]))
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass
        if _stop:
            break
        sl = backoff_sleep(backoff)
        log(f"pumpportal: reconnect in {sl:.1f}s")
        await asyncio.sleep(sl)
        backoff = next_backoff(backoff)


def _account_ws_url():
    key = _secret("HELIUS_API_KEY")
    if key:
        return f"{HELIUS_WS_HOST}/?api-key={key}", "helius"
    return PUBLIC_WS, "public"


async def account_loop():
    """accountSubscribe (processed) on bonding-curve / pool vaults of open+pending mints only."""
    backoff = 1
    while not _stop:
        ws = None
        backend = "public"
        try:
            url, backend = _account_ws_url()
            log(f"accounts: connecting via {backend} (url/key not logged)" if backend == "helius"
                else "accounts: connecting via public mainnet websocket")
            ws = await _connect(url)
            backoff = 1
            patch_status("accounts", up=True, connected_at=iso(), last_error=None, backend=backend)
            # pubkey -> {sub_id, mint, role}
            live = {}
            pending_req = {}  # rpc id -> (pubkey, mint, role)
            rpc_id = 0
            last_sync = 0.0
            last_jup = 0.0

            async def send_rpc(method, params):
                nonlocal rpc_id
                rpc_id += 1
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}))
                return rpc_id

            # first snapshot + subscribe
            async def sync(force_snapshot=False):
                nonlocal last_sync, last_jup
                rows = iter_open_and_pending()
                want = {}  # pubkey -> (mint, role)
                watched = []
                for r in rows:
                    mint = r["mint"]
                    acc = resolve_accounts_for_mint(mint, r.get("pair"))
                    subs = accounts_to_subscribe(acc)
                    if not subs:
                        continue
                    watched.append({"mint": mint, "reason": r["reason"], "accounts": [a for a, _ in subs]})
                    for pk, role in subs:
                        want[pk] = (mint, role)
                _dump(WATCH_OUT, {"watched": watched, "pubkeys": list(want), "backend": backend,
                                  "updated_at": iso(), "note": "open positions + pending fills only"})
                # unsubscribe dropped (never a connection per token: same socket)
                for pk, meta in list(live.items()):
                    if pk not in want:
                        sub_id = meta.get("sub_id")
                        if sub_id is not None:
                            await send_rpc("accountUnsubscribe", [sub_id])
                        live.pop(pk, None)
                # subscribe new
                new = 0
                for pk, (mint, role) in want.items():
                    if pk in live or any(v[0] == pk for v in pending_req.values()):
                        continue
                    rid = await send_rpc("accountSubscribe", [pk, {"encoding": "base64", "commitment": "processed"}])
                    pending_req[rid] = (pk, mint, role)
                    new += 1
                    if new >= 5:
                        break  # spread over ticks; stay well under rate limits
                patch_status("accounts", up=True, backend=backend, subscribed=list(want),
                             watched_mints=[w["mint"] for w in watched])
                # HTTP snapshot on first sync / reconnect so stops aren't missed
                if force_snapshot or (time.time() - last_sync > 30):
                    for r in rows:
                        acc = _accounts.get(r["mint"]) or {}
                        snapshot_account_price(r["mint"], acc, time.time(), source_tag="account_http")
                    # Jupiter backup of the same mints (not for the fill tape)
                    if time.time() - last_jup > 15:
                        last_jup = time.time()
                        try:
                            await asyncio.to_thread(jupiter_snapshot, [r["mint"] for r in rows])
                        except Exception as e:
                            log(f"jupiter snapshot: {e}")
                last_sync = time.time()

            await sync(force_snapshot=True)
            while not _stop:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=8)
                except asyncio.TimeoutError:
                    if time.time() - last_sync >= 4:
                        await sync(force_snapshot=False)
                    continue
                receipt = time.time()
                try:
                    msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                # subscribe/unsubscribe acks
                if "id" in msg and "method" not in msg:
                    rid = msg.get("id")
                    if rid in pending_req:
                        pk, mint, role = pending_req.pop(rid)
                        if msg.get("error"):
                            log(f"accounts: subscribe error {pk[:8]}…: {msg['error']}")
                        else:
                            live[pk] = {"sub_id": msg.get("result"), "mint": mint, "role": role}
                    continue
                if msg.get("method") == "accountNotification":
                    params = msg.get("params") or {}
                    sub_id = params.get("subscription")
                    result = params.get("result") or {}
                    value = result.get("value") or {}
                    slot = (result.get("context") or {}).get("slot")
                    meta = next((v for v in live.values() if v.get("sub_id") == sub_id), None)
                    if not meta:
                        continue
                    data_f = value.get("data")
                    raw_b = None
                    if isinstance(data_f, list) and data_f:
                        import base64
                        try:
                            raw_b = base64.b64decode(data_f[0])
                        except Exception:
                            raw_b = None
                    if not raw_b:
                        continue
                    apply_account_data(None, meta["role"], meta["mint"], raw_b, value.get("owner"),
                                       receipt, slot=slot)
                    mark_go_live("account", receipt)
                    st = _status_skeleton()
                    e = (st.get("accounts") or {}).get("events") or 0
                    patch_status("accounts", up=True, last_event_at=iso(), events=e + 1, backend=backend)
                if receipt - last_sync >= 4:
                    await sync(force_snapshot=False)
            patch_status("accounts", up=False, last_error="socket closed", backend=backend)
        except asyncio.CancelledError:
            patch_status("accounts", up=False, last_error="cancelled")
            raise
        except Exception as e:
            st = _status_skeleton()
            rec = (st.get("accounts") or {}).get("reconnects") or 0
            err = _redact(str(e))[:200]
            patch_status("accounts", up=False, reconnects=rec + 1, last_error=err, backend=backend)
            log("accounts: " + err + " | " + _redact(traceback.format_exc().replace("\n", " | ")[:300]))
            # backup prices so stops aren't missed during the gap
            try:
                rows = iter_open_and_pending()
                await asyncio.to_thread(jupiter_snapshot, [r["mint"] for r in rows])
            except Exception:
                pass
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass
        if _stop:
            break
        sl = backoff_sleep(backoff)
        log(f"accounts: reconnect in {sl:.1f}s")
        await asyncio.sleep(sl)
        backoff = next_backoff(backoff)


async def amain():
    _init_state()
    mark_startup_gap()
    st = _status_skeleton()
    st["latency"] = _summarize_latency()
    st["updated_at"] = iso()
    _dump(STATUS, st)
    log("feeds started: PumpDev new-token, PumpPortal migration, accountSubscribe (open/pending only)")
    tasks = [
        asyncio.create_task(pumpdev_loop(), name="pumpdev"),
        asyncio.create_task(portal_loop(), name="portal"),
        asyncio.create_task(account_loop(), name="accounts"),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        patch_status("pumpdev", up=False)
        patch_status("portal", up=False)
        patch_status("accounts", up=False)
        log("feeds stopped")


def main():
    global _stop

    def stop(_signum=None, _frame=None):
        global _stop
        _stop = True
        log("feeds: shutdown signal")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
