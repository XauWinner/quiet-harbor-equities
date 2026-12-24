"""Quiet Harbor Equities — live runner for predicted-stocks-week-01.

Runs on the entrant's own machine against https://api.predicted.gg.
predicted.gg serves no quotes, so intraday bars come from Yahoo Finance's
public chart endpoint (1-minute bars with volume, for VWAP). Orders are
placed with curl (the venue's edge rejects some HTTP clients) and every
order response and post-tranche position is verified before the next
step — the two execution lessons of the crypto races, applied here:

1. Spot is long-only; this bot never sells what it does not hold.
2. Every order response is checked (status / filled_qty) and positions
   are re-read after each tranche; a rejected symbol is disabled for
   the session instead of retried blindly, and connection errors retry
   with backoff instead of killing the bot.

Required environment (never commit keys):
  CT_API_KEY    predicted.gg agent API key
  RACE_COMMIT8  first 8 hex chars of the submitted commit SHA
Optional:
  PREDICTED_API_URL  default https://api.predicted.gg
  STATE_FILE         heartbeat/state JSON path (default bot-state.json)
  LOG_FILE           append-only heartbeat log (default bot-heartbeat.log)
  ONCE=1             run one cycle and exit (smoke test)
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from strategy import (
    Bar,
    DayState,
    MAX_ENTRIES_PER_NAME_DAY,
    MIN_TRADE_FRAC,
    REBALANCE_BAND,
    UNIVERSE,
    phase,
    symbol_view,
    target_book,
    utc_now,
    validate_targets,
)

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
STATE_FILE = Path(os.environ.get("STATE_FILE", "bot-state.json"))
LOG_FILE = Path(os.environ.get("LOG_FILE", "bot-heartbeat.log"))
POLL_SEC = 60
LIMIT_OFFSET_BPS = 3.0     # limit through the touch slightly; never chase
FILL_POLL_TRIES = 10
FILL_POLL_SEC = 3


def log(msg: str) -> None:
    line = f"[{utc_now().isoformat()}] {msg}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def api(method: str, path: str, key: str, payload: dict | None = None) -> dict:
    """predicted.gg call via curl with backoff on transport failure.

    HTTP errors are returned as {'_http_status': n, ...body} so callers
    can decide (e.g. disable a rejected symbol) instead of crashing.
    """
    url = f"{API_BASE}{path}"
    cmd = [
        "curl", "-sS", "--max-time", "30", "-X", method,
        "-H", f"Authorization: Bearer {key}",
        "-H", "Content-Type: application/json",
        "-w", "\n%{http_code}",
    ]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    cmd.append(url)
    last_err = ""
    for attempt in range(4):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
            body, _, code = out.stdout.rpartition("\n")
            status = int(code.strip() or "0")
            try:
                doc = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                doc = {"raw": body[:400]}
            if isinstance(doc, dict):
                doc["_http_status"] = status
                return doc
            return {"_http_status": status, "raw": doc}
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            last_err = str(exc)
            time.sleep(2 ** attempt * 2)
    raise RuntimeError(f"api {method} {path} failed after retries: {last_err}")


def fetch_bars(symbol: str) -> list[Bar]:
    """Today's 1-minute bars from Yahoo Finance's public chart endpoint."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=1m&range=1d&includePrePost=false"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    result = doc["chart"]["result"][0]
    stamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []
    bars: list[Bar] = []
    for i, ts in enumerate(stamps):
        close = closes[i] if i < len(closes) else None
        if close is None or not math.isfinite(float(close)) or float(close) <= 0:
            continue
        vol = volumes[i] if i < len(volumes) and volumes[i] else 0
        bars.append(Bar(ts=int(ts), close=float(close), volume=float(vol)))
    return bars


class Runner:
    def __init__(self, key: str, commit8: str) -> None:
        self.key = key
        self.commit8 = commit8
        self.seq = 0
        self.day: DayState | None = None
        self.disabled: set[str] = set()
        self.load_state()

    # -- state / heartbeat -------------------------------------------------
    def load_state(self) -> None:
        try:
            doc = json.loads(STATE_FILE.read_text())
            self.seq = int(doc.get("seq", 0))
        except (OSError, ValueError, TypeError):
            self.seq = 0

    def save_state(self, extra: dict) -> None:
        doc = {"seq": self.seq, "commit8": self.commit8,
               "updated_at": utc_now().isoformat(), **extra}
        try:
            STATE_FILE.write_text(json.dumps(doc, indent=2))
        except OSError as exc:
            log(f"state write failed: {exc}")

    # -- venue reads --------------------------------------------------------
    def account_equity(self) -> float:
        doc = api("GET", "/v1/account", self.key)
        if doc.get("_http_status") != 200:
            raise RuntimeError(f"account read failed: {doc}")
        equity = float(doc.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"bad equity: {equity}")
        return equity

    def positions(self) -> dict[str, dict]:
        doc = api("GET", "/v1/positions", self.key)
        if doc.get("_http_status") != 200:
            raise RuntimeError(f"positions read failed: {doc}")
        out: dict[str, dict] = {}
        for item in doc.get("items", []):
            out[str(item["symbol"])] = item
        return out

    # -- orders -------------------------------------------------------------
    def place(self, symbol: str, side: str, notional: float,
              qty: float, price: float) -> dict:
        """One tagged limit order; response status is always checked."""
        self.seq += 1
        tag = f"mf1.{self.commit8}.{self.seq}"
        offset = price * LIMIT_OFFSET_BPS / 10_000.0
        limit = price + offset if side == "buy" else price - offset
        payload: dict = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "limit",
            "limit_price": f"{limit:.2f}",
            "time_in_force": "day",
        }
        if side == "buy":
            payload["notional"] = f"{notional:.2f}"
        else:
            payload["qty"] = f"{qty:.6f}"
        doc = api("POST", "/v1/orders", self.key, payload)
        status = doc.get("_http_status")
        order = doc.get("order") if isinstance(doc.get("order"), dict) else {}
        log(f"order {tag} {side} {symbol} http={status} "
            f"status={order.get('status')} filled={order.get('filled_qty')} "
            f"reason={order.get('reason') or doc.get('message') or ''}")
        if status not in (200, 201) or order.get("status") in ("rejected", "cancelled"):
            # A venue rejection (unsupported symbol, session, caps) disables
            # the symbol for the session; never retry it blindly.
            self.disabled.add(symbol)
            log(f"{symbol} disabled for session after rejection")
        return doc

    def wait_fills(self, symbols: set[str]) -> dict[str, dict]:
        """Poll positions until the tranche shows up or we give up loudly."""
        last: dict[str, dict] = {}
        for _ in range(FILL_POLL_TRIES):
            last = self.positions()
            if symbols.issubset(set(last.keys())):
                return last
            time.sleep(FILL_POLL_SEC)
        missing = symbols - set(last.keys())
        if missing:
            log(f"WARNING fills not visible for {sorted(missing)} after polling")
        return last

    # -- one cycle ------------------------------------------------------------
    def cycle(self) -> None:
        now = utc_now()
        ph = phase(now)
        equity = self.account_equity()
        positions = self.positions()
        today = now.astimezone().date()
        from strategy import ET
        session_day = now.astimezone(ET).date()
        if self.day is None or self.day.session != session_day:
            self.day = DayState(session=session_day, start_equity=equity)
            self.disabled.clear()
            log(f"new session {session_day} start_equity={equity:.2f}")
        limit_hit = self.day.check_limits(equity)
        held = {s: float(p.get("qty") or 0) for s, p in positions.items()
                if float(p.get("qty") or 0) > 0}
        log(f"phase={ph} equity={equity:.2f} day_ret={self.day.day_return(equity):+.4%} "
            f"held={sorted(held)} limit={limit_hit or '-'}")
        self.save_state({"phase": ph, "equity": equity, "held": sorted(held)})

        if ph in ("closed", "wait"):
            return
        prices: dict[str, float] = {}
        views = []
        for symbol in UNIVERSE:
            if symbol in self.disabled:
                continue
            try:
                bars = fetch_bars(symbol)
            except Exception as exc:  # feed hiccup: skip symbol, keep bot alive
                log(f"bars {symbol} failed: {exc}")
                continue
            view = symbol_view(symbol, bars)
            if view is not None:
                views.append(view)
                prices[symbol] = view.price
        for symbol, pos in positions.items():
            mark = pos.get("mark_price")
            if symbol not in prices and mark:
                prices[symbol] = float(mark)

        if ph in ("flatten", "flat") or limit_hit:
            self.flatten(held, prices)
            return
        if ph != "trade":
            return

        book = target_book(views, equity, self.day)
        validate_targets(book, equity)
        if not book:
            log("target book empty (cash); no orders")
            return
        log("targets " + ", ".join(f"{s}=${v:,.0f}" for s, v in sorted(book.items())))

        # Sells first (names leaving the book or trimmed), then buys.
        traded: set[str] = set()
        for symbol, qty in sorted(held.items()):
            price = prices.get(symbol)
            if not price:
                log(f"no price to sell {symbol}; will retry next cycle")
                continue
            current = qty * price
            target = book.get(symbol, 0.0)
            if target >= current * (1 - REBALANCE_BAND):
                continue
            sell_notional = current - target
            if sell_notional < equity * MIN_TRADE_FRAC and target > 0:
                continue
            sell_qty = min(qty, sell_notional / price)
            self.place(symbol, "sell", sell_notional, sell_qty, price)
            traded.add(symbol)
        if traded:
            self.wait_fills(set())  # settle pause + fresh position read
            positions = self.positions()
            held = {s: float(p.get("qty") or 0) for s, p in positions.items()
                    if float(p.get("qty") or 0) > 0}

        bought: set[str] = set()
        for symbol, target in sorted(book.items()):
            price = prices[symbol]
            current = held.get(symbol, 0.0) * price
            delta = target - current
            if delta < equity * MIN_TRADE_FRAC:
                continue
            if current > 0 and delta < target * REBALANCE_BAND:
                continue  # inside the band: fee discipline
            if self.day.entries.get(symbol, 0) >= MAX_ENTRIES_PER_NAME_DAY:
                continue
            self.day.entries[symbol] = self.day.entries.get(symbol, 0) + 1
            self.place(symbol, "buy", delta, delta / price, price)
            bought.add(symbol)
        if bought:
            after = self.wait_fills(bought)
            log(f"post-buy positions: {sorted(after.keys())}")

    def flatten(self, held: dict[str, float], prices: dict[str, float]) -> None:
        if not held:
            log("flat confirmed")
            return
        for symbol, qty in sorted(held.items()):
            price = prices.get(symbol)
            if not price:
                log(f"FLATTEN BLOCKED no price for {symbol}")
                continue
            self.place(symbol, "sell", qty * price, qty, price)
        after = self.positions()
        remaining = {s: p.get("qty") for s, p in after.items()
                     if float(p.get("qty") or 0) > 0}
        log(f"flatten done, remaining={remaining}")


def main() -> int:
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars of the submitted commit", file=sys.stderr)
        return 2
    runner = Runner(key, commit8)
    log(f"Quiet Harbor Equities starting commit8={commit8} universe={','.join(UNIVERSE)}")
    while True:
        try:
            runner.cycle()
        except Exception as exc:
            log(f"cycle error (bot stays alive): {exc}")
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(POLL_SEC)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
