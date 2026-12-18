import ccxt
import pandas as pd
import pytest

from v1.backtester import infer_trade_sides
from v1.bot import MarketMakerBot
from v1.scanner import book_metrics, get_usd_conversion_rates
from v1.screening.process_pairs import normalise_symbol, parse_ratings_html, screen_pairs


# --- screening -------------------------------------------------------------

RATINGS_HTML = """
<table>
  <tr><td><small>btc</small></td><td><span>Comfortable</span></td></tr>
  <tr><td><small>AERO</small></td><td><span> comfortable </span></td></tr>
  <tr><td><small>SHIB</small></td><td><span>Questionable</span></td></tr>
  <tr><td>header row without tags</td></tr>
</table>
"""


def test_parse_ratings_html():
    comfortable, ratings = parse_ratings_html(RATINGS_HTML)
    assert comfortable == {"BTC", "AERO"}
    assert ratings == {"BTC": "comfortable", "AERO": "comfortable", "SHIB": "questionable"}


def test_normalise_symbol_uses_api_then_manual_map():
    api_map = {"XXBT": "XBT", "XXDG": "XDG"}
    assert normalise_symbol("XXBT", api_map) == "BTC"
    assert normalise_symbol("XDG", api_map) == "DOGE"
    assert normalise_symbol("AERO", api_map) == "AERO"


def test_screen_pairs_splits_approved_and_unknown():
    comfortable, ratings = parse_ratings_html(RATINGS_HTML)
    pairs = ["AERO/EUR", "XBT/USD", "SHIB/USD", "NEW/USD", "BADLINE"]
    approved, unmatched = screen_pairs(pairs, comfortable, ratings, {})
    assert approved == ["AERO/EUR", "XBT/USD"]
    assert unmatched == ["NEW"]            # SHIB is rated, just not Comfortable


# --- scanner ---------------------------------------------------------------

class FakeKraken:
    def __init__(self, prices):
        self.prices = prices

    def fetch_ticker(self, symbol):
        if symbol not in self.prices:
            raise ccxt.BadSymbol(symbol)
        return {"last": self.prices[symbol]}


def test_usd_rates_direct_inverse_and_missing():
    client = FakeKraken({"EUR/USD": 1.10, "USD/CAD": 1.25, "BTC/USD": 50_000})
    pairs = ["A/USD", "B/EUR", "C/CAD", "D/BTC", "E/USDT", "F/XYZ"]
    rates = get_usd_conversion_rates(client, pairs)
    assert rates["EUR"] == pytest.approx(1.10)
    assert rates["CAD"] == pytest.approx(0.8)          # 1 / 1.25 from the inverse pair
    assert rates["BTC"] == rates["XBT"] == 50_000
    assert rates["USDT"] == 1.0
    assert "XYZ" not in rates


def test_book_metrics():
    book = {"bids": [[99.0, 1.0], [98.0, 2.0]], "asks": [[101.0, 1.0], [102.0, 1.0]]}
    spread, mid, bid_depth, ask_depth = book_metrics(book)
    assert mid == 100.0
    assert spread == pytest.approx(0.02)
    assert bid_depth == pytest.approx(99 + 196)
    assert ask_depth == pytest.approx(101 + 102)
    assert book_metrics({"bids": [], "asks": [[1, 1]]}) is None


# --- bot and backtester ----------------------------------------------------

def make_bot(**overrides):
    params = dict(pair="MANA/USD", max_inventory=500, base_spread=0.003, skew_intensity=0.1,
                  order_size_quote=25, relist_threshold=0.0005, trade_flow_intensity=0.2)
    params.update(overrides)
    return MarketMakerBot(**params)


def test_quotes_symmetric_when_flat():
    bid, ask = make_bot().calculate_quotes(99.9, 100.1)
    assert bid == pytest.approx(100 * (1 - 0.0015))
    assert ask == pytest.approx(100 * (1 + 0.0015))


def test_long_inventory_skews_quotes_down():
    bot = make_bot()
    flat_bid, _ = bot.calculate_quotes(99.9, 100.1)
    bot.inventory = 250
    long_bid, _ = bot.calculate_quotes(99.9, 100.1)
    assert long_bid < flat_bid


def test_buy_flow_skews_quotes_up():
    bot = make_bot()
    flat_bid, _ = bot.calculate_quotes(99.9, 100.1)
    for _ in range(5):
        bot.update_market_state(side=1, volume=0.25)
    assert bot.calculate_quotes(99.9, 100.1)[0] > flat_bid


def test_invalid_book_gives_no_quotes():
    assert make_bot().calculate_quotes(100, 100) == (None, None)


def test_reconcile_and_fill_cycle():
    bot = make_bot()
    actions = bot.reconcile_orders(99.9, 100.1)
    assert [a["side"] for a in actions] == ["buy"]          # nothing to sell yet
    order = bot.active_buy_order
    bot.on_fill(order["id"], "buy", order["price"], order["size"])
    assert bot.active_buy_order is None
    assert bot.inventory == pytest.approx(order["size"])
    assert bot.quote_balance == pytest.approx(1000 - 25)
    sides = [a["side"] for a in bot.reconcile_orders(99.9, 100.1) if a["action"] == "PLACE"]
    assert sides == ["buy", "sell"]


def test_tick_rule_side_inference():
    sides = infer_trade_sides(pd.Series([1.0, 1.1, 1.1, 1.0, 1.0, 1.2]))
    assert sides.tolist() == [1, 1, 1, -1, -1, 1]
