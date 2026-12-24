"""Offline verification for Quiet Harbor Equities.

Run: python3 selftest.py
Covers the hard guards (caps reject over-limit books), the session
clock (early close Dec 24, flat-before-close), the daily stop/lock,
signal behaviour on synthetic tapes, and an honest fee-aware
simulation of the remaining sessions under several market regimes.
The simulation is a sanity check on variance and fees, not a promise:
live markets owe this bot nothing.
"""

from __future__ import annotations

import math
import random
from datetime import date, datetime, time

from main import validate_bind
from strategy import (
    ET,
    MAX_GROSS_FRAC,
    MAX_POSITION_FRAC,
    UNIVERSE,
    Bar,
    DayState,
    mppm_gamma10,
    phase,
    symbol_view,
    target_book,
    validate_targets,
)

EQUITY = 100_000.0


def expect_raise(fn, label: str) -> None:
    try:
        fn()
    except ValueError:
        print(f"  guard rejects {label}: OK")
        return
    raise AssertionError(f"guard FAILED to reject {label}")


def test_guards() -> None:
    print("guards:")
    ok_book = {s: EQUITY * 0.05 for s in UNIVERSE[:8]}
    validate_targets(ok_book, EQUITY)
    print("  diversified in-cap book passes: OK")
    expect_raise(
        lambda: validate_targets({s: EQUITY * (MAX_POSITION_FRAC + 0.01)
                                  for s in UNIVERSE[:8]}, EQUITY),
        "per-position cap breach")
    expect_raise(
        lambda: validate_targets({s: EQUITY * MAX_POSITION_FRAC
                                  for s in UNIVERSE}, EQUITY),
        "gross cap breach")
    expect_raise(
        lambda: validate_targets({"SPY": EQUITY * 0.05}, EQUITY),
        "concentrated book below diversification floor")
    expect_raise(
        lambda: validate_targets({s: -1000.0 for s in UNIVERSE[:8]}, EQUITY),
        "short (negative) notional")
    expect_raise(
        lambda: validate_targets({**ok_book, "DOGE": 100.0}, EQUITY),
        "out-of-universe symbol")
    expect_raise(lambda: validate_bind(b'{"handle": "<your-agent-handle>"}'),
                 "placeholder PREDICTED.json")
    expect_raise(lambda: validate_bind(b"x" * 20_000),
                 "oversize PREDICTED.json")


def test_clock() -> None:
    print("session clock (ET):")
    cases = [
        (datetime(2026, 12, 24, 9, 45, tzinfo=ET), "wait"),
        (datetime(2026, 12, 24, 10, 30, tzinfo=ET), "trade"),
        (datetime(2026, 12, 24, 12, 35, tzinfo=ET), "flatten"),  # early close 13:00
        (datetime(2026, 12, 24, 12, 55, tzinfo=ET), "flat"),
        (datetime(2026, 12, 25, 11, 0, tzinfo=ET), "closed"),    # Christmas
        (datetime(2026, 12, 26, 11, 0, tzinfo=ET), "closed"),    # Saturday
        (datetime(2026, 12, 28, 11, 0, tzinfo=ET), "trade"),
        (datetime(2026, 12, 30, 15, 35, tzinfo=ET), "flatten"),
        (datetime(2026, 12, 30, 16, 5, tzinfo=ET), "closed"),
    ]
    for when, want in cases:
        got = phase(when)
        assert got == want, f"{when} phase {got} != {want}"
        print(f"  {when:%a %d %b %H:%M} -> {got}: OK")


def test_day_limits() -> None:
    print("daily limits:")
    day = DayState(session=date(2026, 12, 28), start_equity=EQUITY)
    assert day.check_limits(EQUITY * 0.998) == ""
    assert day.check_limits(EQUITY * 0.9964) == "stop" and day.halted
    print("  -0.36% day triggers stop + halt: OK")
    day2 = DayState(session=date(2026, 12, 29), start_equity=EQUITY)
    assert day2.check_limits(EQUITY * 1.0051) == "lock" and day2.locked
    print("  +0.51% day triggers profit lock: OK")
    assert target_book([], EQUITY, day) == {}
    print("  halted day produces empty book: OK")


def synthetic_bars(seed: int, drift: float, vol: float, n: int = 180) -> list[Bar]:
    rng = random.Random(seed)
    price = 100.0
    bars = []
    for i in range(n):
        price *= math.exp(drift + rng.gauss(0, vol))
        bars.append(Bar(ts=i * 60, close=price, volume=10_000.0))
    return bars


def test_signal_and_book() -> None:
    print("signal + book on synthetic tapes:")
    calm_up = [symbol_view(s, synthetic_bars(100 + i, 0.00004, 0.0006))
               for i, s in enumerate(UNIVERSE)]
    views = [v for v in calm_up if v is not None]
    day = DayState(session=date(2026, 12, 28), start_equity=EQUITY)
    book = target_book(views, EQUITY, day)
    gross = sum(book.values()) / EQUITY
    print(f"  calm uptrend: {len(book)} names, gross {gross:.1%}")
    assert len(book) >= 6 and gross <= MAX_GROSS_FRAC + 1e-9
    assert all(v <= EQUITY * MAX_POSITION_FRAC + 1e-6 for v in book.values())

    wild = [symbol_view(s, synthetic_bars(200 + i, 0.0, 0.004))
            for i, s in enumerate(UNIVERSE)]
    wild_views = [v for v in wild if v is not None]
    wild_book = target_book(wild_views, EQUITY, day)
    wild_gross = sum(wild_book.values()) / EQUITY
    print(f"  wild tape: {len(wild_book)} names, gross {wild_gross:.1%}")
    assert wild_gross < gross, "vol targeting must shrink the wild book"

    crash = [symbol_view(s, synthetic_bars(300 + i, -0.0006, 0.0012))
             for i, s in enumerate(UNIVERSE)]
    crash_views = [v for v in crash if v is not None]
    crash_book = target_book(crash_views, EQUITY, day)
    print(f"  downtrend: {len(crash_book)} names, gross "
          f"{sum(crash_book.values()) / EQUITY:.1%}")
    assert sum(crash_book.values()) < sum(book.values())


def simulate(regime: str, drift: float, vol: float, corr: float,
             days: int = 4, paths: int = 400) -> dict:
    """Fee-aware intraday sim: enter mid-morning at vol-targeted gross,
    hold a diversified basket, flatten before close, daily stop/lock.
    One round trip per name per day at ASSUMED_FEE_BPS per fill."""
    from strategy import ASSUMED_FEE_BPS, DAILY_LOCK_FRAC, DAILY_STOP_FRAC
    rng = random.Random(sum(regime.encode()) * 7919)
    fee = ASSUMED_FEE_BPS / 10_000.0
    mppms, worst_days = [], []
    for _ in range(paths):
        rets = []
        for _day in range(days):
            # Basket day return: common factor + idiosyncratic, 8 names.
            gross = 0.30
            factor = rng.gauss(drift, vol)
            names = [factor * math.sqrt(corr)
                     + rng.gauss(0, vol * math.sqrt(1 - corr))
                     for _ in range(8)]
            basket = sum(names) / len(names)
            r = gross * basket - 2 * fee * gross
            r = max(r, DAILY_STOP_FRAC - 2 * fee * gross)  # stop slippage
            r = min(r, DAILY_LOCK_FRAC)
            rets.append(r)
        # Dec 23 split is a flat day for a late joiner: include it.
        mppms.append(mppm_gamma10([0.0] + rets))
        worst_days.append(min(rets))
    mppms.sort()
    return {
        "regime": regime,
        "median_mppm": mppms[len(mppms) // 2],
        "p10_mppm": mppms[len(mppms) // 10],
        "p90_mppm": mppms[9 * len(mppms) // 10],
        "share_positive": sum(1 for m in mppms if m > 0) / len(mppms),
        "worst_day_p10": sorted(worst_days)[len(worst_days) // 10],
    }


def test_simulation() -> None:
    print("fee-aware simulation, 4 remaining sessions + 1 flat split, "
          "10bps/fill, gross 30%:")
    regimes = [
        ("calm drift up", 0.0012, 0.006, 0.5),
        ("flat chop", 0.0, 0.007, 0.5),
        ("downtrend", -0.002, 0.009, 0.6),
        ("wild tape", 0.0, 0.016, 0.7),
    ]
    for name, drift, vol, corr in regimes:
        s = simulate(name, drift, vol, corr)
        print(f"  {name:14s} median MPPM {s['median_mppm']:+.3f} "
              f"p10 {s['p10_mppm']:+.3f} p90 {s['p90_mppm']:+.3f} "
              f"P(MPPM>0) {s['share_positive']:.0%} "
              f"worst-day p10 {s['worst_day_p10']:+.2%}")
    print("  note: drift is an assumption, not alpha; fees alone cost "
          "~0.06%/day at 30% gross and 10bps/fill.")


def test_mppm() -> None:
    print("mppm:")
    assert mppm_gamma10([0.0] * 5) == 0.0
    steady = mppm_gamma10([0.001] * 5)
    lottery = mppm_gamma10([0.02, -0.025, 0.0, 0.0, 0.0])
    print(f"  steady +0.10%/day MPPM {steady:+.3f} vs "
          f"lottery +2%/-2.5% MPPM {lottery:+.3f}")
    assert steady > 0 > lottery


if __name__ == "__main__":
    test_guards()
    test_clock()
    test_day_limits()
    test_signal_and_book()
    test_mppm()
    test_simulation()
    print("ALL SELFTESTS PASSED")
