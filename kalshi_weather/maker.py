"""Maker variant of the 5pm longshot, paper only: rest a NO bid instead of paying the YES bid.

Why: the taker version pays 1 - (YES bid) plus a 7% taker fee, and the fee alone eats about a
fifth of the gross profit. Experiment #23 (dev, 472 trades) resting 1c under the YES ask with
the 1.75% maker fee earned +2.15c per contract, 95% CI [+1.37, +2.80], about twice the taker's
+1.09c. The holdout (#24, 65 trades) was too small to confirm it, so it runs here as a forward
paper test next to longshot_5pm, without changing that strategy's sizing.

Rule (experiment #39, pre-registered 2026-12-09):
  * 5pm local on the day before the event, on brackets whose YES ask is <= 6c and whose
    spread (ask - bid) is >= 2c, offer YES at (ask - 1c), i.e. buy NO at 1 - (ask - 1c).
  * The order rests until midnight local at the start of the event day.
  * Fills come from Kalshi's public trade tape: YES-taker trades at our price or better after
    the order was placed, up to our size. Unfilled at expiry -> 'expired' (never traded);
    partly filled -> trades only the filled part. Paper cannot see queue position, so a fill
    at exactly our price is assumed to be ours (we set a new, better price level).
  * Judged like the other experiments: 95% CI above zero and both halves positive.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .strategy import Signal, taker_fee

MAKER_FEE = 0.0175


@dataclass
class MakerConfig:
    name: str = "maker_5pm"
    hour: int = 17                 # local hour on the day before the event
    max_yes_ask: float = 0.06      # only brackets whose YES ask is at most this
    min_spread: float = 0.02       # need room to improve the ask by 1c and stay above the bid
    improve: float = 0.01          # offer this much under the YES ask
    contracts: int = 20
    fee_rate: float = MAKER_FEE


MAKER = MakerConfig()


def maker_signal(ticker: str, event_ticker: str, yes_bid: float | None, yes_ask: float | None,
                 cfg: MakerConfig) -> Signal | None:
    """Resting NO bid at 1 - (YES ask - 1c), or None if the bracket doesn't qualify."""
    if yes_ask is None or not 0 < yes_ask <= cfg.max_yes_ask + 1e-9:
        return None
    if yes_ask - (yes_bid or 0.0) < cfg.min_spread - 1e-9:
        return None
    offer = round(yes_ask - cfg.improve, 4)
    if offer < 0.01 or cfg.contracts < 1:
        return None
    price = round(1.0 - offer, 4)
    fee = taker_fee(price, cfg.contracts, cfg.fee_rate)
    return Signal(ticker, event_ticker, "no", price, prob=price,
                  edge=round(-fee / cfg.contracts, 4), contracts=cfg.contracts, fee=fee)


def expiry(event_ticker: str, tz: str) -> datetime | None:
    """Midnight local at the start of the event day."""
    from .kalshi import event_date
    d = event_date(event_ticker)
    return None if d is None else datetime.combine(d, time(0), ZoneInfo(tz))


def run_maker_paper(kalshi, ledger, cities, cfg: MakerConfig = MAKER, now=None, log=print) -> list:
    """Place resting paper NO bids on tomorrow's qualifying brackets."""
    from .kalshi import event_date
    now = now or datetime.now(timezone.utc)
    placed = []
    for city in cities:
        target = now.astimezone(ZoneInfo(city.tz)).date() + timedelta(days=1)
        brackets = [b for b in kalshi.markets(city.series, status="open")
                    if event_date(b.event_ticker) == target]
        n = 0
        for b in brackets:
            if ledger.has_ticker(b.ticker, cfg.name):
                continue
            q = kalshi.orderbook(b.ticker)
            sig = maker_signal(b.ticker, b.event_ticker, q["yes_bid"], q["yes_ask"], cfg)
            if sig is None:
                continue
            ledger.record(city.key, sig, strategy=cfg.name, status="resting")
            placed.append(sig)
            n += 1
            log(f"[{city.key}] {cfg.name}: PAPER REST {sig.contracts}x NO {sig.ticker} @ ${sig.price:.2f} "
                f"(YES ask {q['yes_ask']:.2f}, bid {q['yes_bid'] or 0:.2f})")
        if not n:
            log(f"[{city.key}] {cfg.name} {target}: no bracket with YES ask <= {cfg.max_yes_ask:.2f} "
                f"and spread >= {cfg.min_spread:.2f}")
    return placed


def filled_quantity(tape: list[dict], offer: float, after_ts: float, until_ts: float) -> float:
    """Contracts that YES takers bought at our offer or better inside (after_ts, until_ts]."""
    return sum(t["count"] for t in tape
               if t["taker_side"] == "yes" and t["yes_price"] is not None
               and t["yes_price"] >= offer - 1e-9 and after_ts < t["ts"] <= until_ts)


def fill_resting(kalshi, ledger, now=None, log=print) -> int:
    """Turn resting maker orders into open trades (filled) or expired ones. Returns changes."""
    from .config import CITIES
    now = now or datetime.now(timezone.utc)
    changed = 0
    for t in ledger.resting_trades():
        city = CITIES.get(t["city"])
        exp = expiry(t["event_ticker"], city.tz) if city else None
        if exp is None:
            ledger.expire(t["id"])
            changed += 1
            continue
        opened = datetime.fromisoformat(t["opened_at"]).timestamp()
        until = min(now, exp).timestamp()
        offer = round(1.0 - t["price"], 4)
        tape = kalshi.trades(t["ticker"], min_ts=int(opened), max_ts=int(until) + 1)
        n = min(t["contracts"], math.floor(filled_quantity(tape, offer, opened, until) + 1e-9))
        if n >= t["contracts"]:
            ledger.fill(t["id"], t["contracts"], t["fee"])
            log(f"filled {t['contracts']}x NO {t['ticker']} @ ${t['price']:.2f}")
            changed += 1
        elif now >= exp:
            if n >= 1:
                ledger.fill(t["id"], n, taker_fee(t["price"], n, MAKER_FEE))
                log(f"partly filled {n}/{t['contracts']}x NO {t['ticker']} @ ${t['price']:.2f}")
            else:
                ledger.expire(t["id"])
                log(f"expired unfilled NO {t['ticker']} @ ${t['price']:.2f}")
            changed += 1
    return changed
