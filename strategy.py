"""Quiet Harbor Equities — pure strategy logic for predicted-stocks-week-01.

Design follows one fact: the rank key is annualized MPPM(gamma=10) over five
NYSE daily splits. Gamma 10 punishes variance and drawdown far harder than it
rewards raw profit, so this bot is built to never have a bad day:

- diversified long-only basket of liquid US names (spot cannot short),
- volatility targeting: gross exposure shrinks automatically when the tape
  is wild and only reaches its cap when the tape is calm,
- hard caps per position and on gross exposure, plus a daily stop that
  flattens everything and halts for the session,
- flat before every close (overnight/weekend gaps are unpaid variance),
- mid-session trading only, limit orders, no chasing,
- a simple signal: light intraday trend plus mean reversion toward VWAP,
  filtered by realized volatility. Five sessions cannot prove a complex
  model; they can only kill a careless account.

Everything in this module is pure and deterministic so it can be unit
tested offline. Live I/O lives in bot.py.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Twelve liquid names: two index ETFs anchor the basket, ten mega-cap
# singles diversify it. SPY/AAPL/NVDA are named in the official rules;
# the rest are ordinary supported-class stock symbols, and bot.py disables
# any symbol the venue rejects instead of retrying it.
UNIVERSE: tuple[str, ...] = (
    "SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN",
    "META", "GOOGL", "AVGO", "JPM", "XOM", "UNH",
)

# Race sessions (America/New_York). Dec 24 closes early at 13:00 ET;
# Dec 25 and the weekend are shut. Dec 23 was the first split and is
# already a flat day for a late joiner.
SESSIONS: dict[date, time] = {
    date(2026, 12, 23): time(16, 0),
    date(2026, 12, 24): time(13, 0),
    date(2026, 12, 28): time(16, 0),
    date(2026, 12, 29): time(16, 0),
    date(2026, 12, 30): time(16, 0),
}
OPEN_ET = time(9, 30)
TRADE_START_ET = time(10, 30)      # skip the opening auction chaos
FLATTEN_BEFORE_CLOSE = timedelta(minutes=30)
HARD_FLAT_BEFORE_CLOSE = timedelta(minutes=10)

# Hard risk caps. These are guards, not suggestions: validate_targets()
# rejects any target book that breaks them.
MAX_POSITION_FRAC = 0.06          # no single name above 6% of equity
MAX_GROSS_FRAC = 0.40             # never more than 40% gross long; at a
                                  # worst-case 10bps fill fee a 40% round
                                  # trip costs 0.08% of equity, already
                                  # most of a good day's edge
MIN_GROSS_FRAC = 0.15             # below this the day is not worth fees
DAILY_STOP_FRAC = -0.0035         # -0.35% on the day: flatten and halt
DAILY_LOCK_FRAC = 0.005           # +0.50% on the day: bank it, flatten
TARGET_DAILY_VOL = 0.0022         # vol-target for the whole book; gamma=10
                                  # taxes variance at ~5x, so the book is
                                  # sized for smoothness, not excitement
MIN_NAMES = 6                     # diversification floor to trade at all
MIN_TRADE_FRAC = 0.004            # ignore rebalances under 0.4% of equity
REBALANCE_BAND = 0.30             # only trade if target moved >30% relative
MAX_ENTRIES_PER_NAME_DAY = 2      # fee discipline: no churn
ASSUMED_FEE_BPS = 10.0            # worst-case fill fee used in sims/guards


@dataclass
class Bar:
    ts: int
    close: float
    volume: float


@dataclass
class SymbolView:
    symbol: str
    price: float
    vwap: float
    trend: float        # EMA fast vs slow, fractional
    vwap_dev: float     # price vs VWAP, fractional
    realized_vol: float # annualized from 1-minute log returns
    score: float = 0.0


@dataclass
class DayState:
    """Per-session bookkeeping the guards rely on."""

    session: date
    start_equity: float
    halted: bool = False
    locked: bool = False
    entries: dict[str, int] = field(default_factory=dict)

    def day_return(self, equity: float) -> float:
        if self.start_equity <= 0:
            return 0.0
        return equity / self.start_equity - 1.0

    def check_limits(self, equity: float) -> str:
        """Return 'stop', 'lock', or '' — and latch the state."""
        r = self.day_return(equity)
        if r <= DAILY_STOP_FRAC:
            self.halted = True
            return "stop"
        if r >= DAILY_LOCK_FRAC:
            self.locked = True
            return "lock"
        return ""


def session_close(day: date) -> datetime | None:
    close_t = SESSIONS.get(day)
    if close_t is None:
        return None
    return datetime.combine(day, close_t, tzinfo=ET)


def phase(now: datetime) -> str:
    """Where are we in the race clock? now must be timezone-aware.

    Returns one of: 'closed' (not a session / outside hours),
    'wait' (session day, before the calm trading window),
    'trade' (mid-session window), 'flatten' (wind down), 'flat'
    (must already be flat).
    """
    local = now.astimezone(ET)
    close = session_close(local.date())
    if close is None:
        return "closed"
    open_dt = datetime.combine(local.date(), OPEN_ET, tzinfo=ET)
    start_dt = datetime.combine(local.date(), TRADE_START_ET, tzinfo=ET)
    if local < open_dt or local >= close:
        return "closed"
    if local >= close - HARD_FLAT_BEFORE_CLOSE:
        return "flat"
    if local >= close - FLATTEN_BEFORE_CLOSE:
        return "flatten"
    if local < start_dt:
        return "wait"
    return "trade"


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def realized_vol_annualized(closes: list[float]) -> float:
    """Annualized vol from 1-minute closes (390 minutes/day, 252 days)."""
    rets = [
        math.log(b / a)
        for a, b in zip(closes, closes[1:])
        if a > 0 and b > 0
    ]
    if len(rets) < 10:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(390 * 252)


def symbol_view(symbol: str, bars: list[Bar]) -> SymbolView | None:
    clean = [b for b in bars if b.close > 0]
    if len(clean) < 30:
        return None
    closes = [b.close for b in clean]
    price = closes[-1]
    vol_sum = sum(b.volume for b in clean if b.volume > 0)
    if vol_sum > 0:
        vwap = sum(b.close * b.volume for b in clean if b.volume > 0) / vol_sum
    else:
        vwap = sum(closes) / len(closes)
    fast = ema(closes[-60:], 12)
    slow = ema(closes[-120:], 39)
    trend = (fast / slow - 1.0) if slow > 0 else 0.0
    vwap_dev = (price / vwap - 1.0) if vwap > 0 else 0.0
    view = SymbolView(
        symbol=symbol,
        price=price,
        vwap=vwap,
        trend=trend,
        vwap_dev=vwap_dev,
        realized_vol=realized_vol_annualized(closes[-120:]),
    )
    view.score = signal_score(view)
    return view


def signal_score(view: SymbolView) -> float:
    """Light trend + VWAP mean reversion, volatility filtered.

    Trend pays when the tape drifts; buying a dip below VWAP inside an
    uptrend pays when it chops. Chasing a name already far above VWAP
    pays neither, so the reversion term turns negative up there.
    A name whose realized vol is extreme is vetoed outright.
    """
    if view.realized_vol > 0.90:      # >90% annualized: stand aside
        return -1.0
    if view.vwap_dev > 0.012:         # >1.2% above VWAP: chasing, veto
        return -0.5
    trend_term = max(-1.0, min(1.0, view.trend / 0.002))
    # Best entry is modestly below VWAP. Sitting above VWAP inside an
    # uptrend is normal and only mildly penalized; far above VWAP
    # (>0.6%) is a chase and is penalized hard.
    if view.vwap_dev <= 0:
        revert_term = max(-1.0, min(1.0, -view.vwap_dev / 0.004))
    elif view.vwap_dev <= 0.006:
        revert_term = -0.3 * (view.vwap_dev / 0.006)
    else:
        revert_term = max(-1.0, -0.3 - (view.vwap_dev - 0.006) / 0.004)
    vol_penalty = max(0.0, (view.realized_vol - 0.35)) * 0.8
    return 0.65 * trend_term + 0.35 * revert_term - vol_penalty


def gross_target(views: list[SymbolView]) -> float:
    """Volatility-targeted gross exposure fraction.

    Scales the book so its expected daily volatility sits near
    TARGET_DAILY_VOL, hard-capped at MAX_GROSS_FRAC. A wild tape
    automatically trades smaller; a calm tape may use the full cap.
    """
    vols = [v.realized_vol for v in views if v.realized_vol > 0]
    if not vols:
        return 0.0
    median_vol = sorted(vols)[len(vols) // 2]
    # Diversified basket vol is well below single-name vol; 0.55 is a
    # deliberately conservative correlation haircut, not a fit.
    basket_daily_vol = median_vol * 0.55 / math.sqrt(252)
    if basket_daily_vol <= 0:
        return 0.0
    gross = TARGET_DAILY_VOL / basket_daily_vol
    return max(0.0, min(MAX_GROSS_FRAC, gross))


def target_book(
    views: list[SymbolView], equity: float, day: DayState
) -> dict[str, float]:
    """Target notional per symbol (long only, diversified, capped).

    Only positive-score names are held, weighted by score with a
    per-name cap; if fewer than MIN_NAMES qualify, the book stays in
    cash — a concentrated book is exactly what gamma=10 destroys.
    """
    if equity <= 0 or day.halted or day.locked:
        return {}
    picked = [v for v in views if v.score > 0.05]
    activity_floor = False
    if len(picked) < MIN_NAMES:
        # The race gate needs >=10 window fills; a permanently cash book
        # scores invalid, which is worse than a small diversified book.
        # Fall back to the least-bad names at reduced gross — but never
        # into a vetoed (extreme-vol) or strongly negative tape.
        ranked = sorted(views, key=lambda v: v.score, reverse=True)
        if len(ranked) >= MIN_NAMES and ranked[0].score > -0.2:
            picked = ranked[:8]
            activity_floor = True
        else:
            return {}
    gross = gross_target(picked)
    if activity_floor:
        gross = min(gross, 0.25)
    if gross < MIN_GROSS_FRAC:
        return {}
    weights = {v.symbol: max(v.score, 0.0) + 0.05 for v in picked}
    total_weight = sum(weights.values())
    book: dict[str, float] = {}
    for v in picked:
        weight = gross * (weights[v.symbol] / total_weight)
        weight = min(weight, MAX_POSITION_FRAC)
        if weight * equity >= equity * MIN_TRADE_FRAC:
            book[v.symbol] = weight * equity
    # Re-check the diversification floor after capping/trimming.
    if len(book) < MIN_NAMES:
        return {}
    validate_targets(book, equity)
    return book


def validate_targets(book: dict[str, float], equity: float) -> None:
    """Hard guard: raise on any book that breaks a risk cap.

    Tested to reject over-cap input; bot.py calls this before every
    order batch so a strategy bug can never reach the venue.
    """
    if equity <= 0:
        raise ValueError("equity must be positive")
    gross = 0.0
    for symbol, notional in book.items():
        if symbol not in UNIVERSE:
            raise ValueError(f"{symbol} not in universe")
        if not math.isfinite(notional) or notional < 0:
            raise ValueError(f"{symbol} notional must be finite and >= 0 (long only)")
        if notional > equity * MAX_POSITION_FRAC + 1e-6:
            raise ValueError(f"{symbol} exceeds per-position cap")
        gross += notional
    if gross > equity * MAX_GROSS_FRAC + 1e-6:
        raise ValueError("book exceeds gross exposure cap")
    if book and len(book) < MIN_NAMES:
        raise ValueError("book below diversification floor")


def mppm_gamma10(daily_returns: list[float]) -> float:
    """Annualized MPPM(gamma=10), rf=0, exactly as the rules define it."""
    if not daily_returns:
        return 0.0
    terms = []
    for r in daily_returns:
        if 1.0 + r <= 0:
            return -100.0
        terms.append((1.0 + r) ** -9)
    return (252.0 / -9.0) * math.log(sum(terms) / len(terms))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
