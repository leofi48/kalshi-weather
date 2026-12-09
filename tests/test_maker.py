"""Maker variant: signal rule, resting orders, fills from the trade tape, expiry."""
from datetime import date, datetime, timezone

from kalshi_weather.brain import Brain
from kalshi_weather.config import CITIES
from kalshi_weather.ledger import Ledger
from kalshi_weather.maker import MakerConfig, fill_resting, maker_signal, run_maker_paper
from tests.fakes import FakeKalshi, World

QUIET = dict(log=lambda *a: None)


def test_signal_rule():
    cfg = MakerConfig(contracts=20)
    assert maker_signal("T", "E", 0.01, None, cfg) is None          # no ask
    assert maker_signal("T", "E", 0.05, 0.07, cfg) is None          # ask above 6c
    assert maker_signal("T", "E", 0.03, 0.04, cfg) is None          # spread under 2c
    s = maker_signal("T", "E", 0.01, 0.04, cfg)
    assert (s.side, s.price, s.contracts) == ("no", 0.97, 20)       # offer YES at 3c = NO at 97c
    assert s.fee == 0.02                                            # ceil(0.0175*20*.97*.03) = 2c
    assert maker_signal("T", "E", None, 0.03, cfg).price == 0.98    # no bid counts as 0


def _setup(tmp_path):
    city = CITIES["nyc"]
    w = World(city, date(2025, 1, 1), 10, seed=1)
    d = date(2027, 1, 30)
    w.forecasts[d] = 70.0
    k = FakeKalshi(w, open_date=d)
    brackets = k.markets(city.series, status="open")
    for i, b in enumerate(brackets):
        w.prices[b.ticker] = (0.01, 0.04) if i == 0 else (0.40, 0.42)
    led = Ledger(str(tmp_path / "p.db"))
    return city, k, led, brackets[0].ticker


def test_rests_once_and_is_ignored_until_filled(tmp_path):
    city, k, led, ticker = _setup(tmp_path)
    now = datetime(2027, 1, 29, 22, tzinfo=timezone.utc)          # 5pm EST the day before
    assert len(run_maker_paper(k, led, [city], now=now, **QUIET)) == 1
    assert run_maker_paper(k, led, [city], now=now, **QUIET) == []
    assert led.summary("maker_5pm")["total_trades"] == 0           # resting is not a trade
    assert led.open_trades() == [] and len(led.resting_trades()) == 1
    assert Brain(led).review("maker_5pm")[1].trades == 0


def test_fill_partial_and_expiry(tmp_path):
    city, k, led, ticker = _setup(tmp_path)
    placed = datetime(2027, 1, 29, 22, tzinfo=timezone.utc)
    run_maker_paper(k, led, [city], now=placed, **QUIET)
    opened = datetime.fromisoformat(led.resting_trades()[0]["opened_at"]).timestamp()
    tape = [{"ts": opened - 10, "yes_price": 0.05, "count": 50.0, "taker_side": "yes"},  # before us
            {"ts": opened + 10, "yes_price": 0.02, "count": 50.0, "taker_side": "yes"},  # below offer
            {"ts": opened + 20, "yes_price": 0.04, "count": 50.0, "taker_side": "no"},   # sellers
            {"ts": opened + 30, "yes_price": 0.03, "count": 7.5, "taker_side": "yes"}]   # ours
    k.trades = lambda t, min_ts=None, max_ts=None: tape
    early = datetime.fromtimestamp(opened + 60, timezone.utc)
    assert fill_resting(k, led, now=early, **QUIET) == 0            # 7 of 20, still resting
    late = datetime(2027, 1, 30, 6, tzinfo=timezone.utc)           # past midnight EST
    assert fill_resting(k, led, now=late, **QUIET) == 1
    t = led.open_trades()[0]
    assert (t["contracts"], t["price"], t["fee"]) == (7, 0.97, 0.01)
    assert led.summary("maker_5pm")["total_trades"] == 1


def test_full_fill_and_unfilled_expiry(tmp_path):
    city, k, led, ticker = _setup(tmp_path)
    run_maker_paper(k, led, [city], now=datetime(2027, 1, 29, 22, tzinfo=timezone.utc), **QUIET)
    opened = datetime.fromisoformat(led.resting_trades()[0]["opened_at"]).timestamp()
    k.trades = lambda t, min_ts=None, max_ts=None: [
        {"ts": opened + 5, "yes_price": 0.04, "count": 25.0, "taker_side": "yes"}]
    assert fill_resting(k, led, now=datetime.fromtimestamp(opened + 60, timezone.utc), **QUIET) == 1
    assert led.open_trades()[0]["contracts"] == 20

    city, k, led, ticker = _setup(tmp_path / "b")
    run_maker_paper(k, led, [city], now=datetime(2027, 1, 29, 22, tzinfo=timezone.utc), **QUIET)
    k.trades = lambda t, min_ts=None, max_ts=None: []
    assert fill_resting(k, led, now=datetime(2027, 1, 30, 6, tzinfo=timezone.utc), **QUIET) == 1
    assert led.resting_trades() == [] and led.open_trades() == []
    assert led.db.execute("SELECT status FROM trades").fetchone()[0] == "expired"
