import pytest

from apex.risk_manager import RiskManager, normalise_currency


@pytest.mark.parametrize("code, expected", [
    ("ZUSD", "USD"), ("ZEUR", "EUR"), ("XXBT", "XBT"),
    ("USD", "USD"), ("USDT", "USDT"), ("USDC", "USDC"), ("XTZ", "XTZ"), ("gbp", "GBP"),
])
def test_normalise_currency(code, expected):
    assert normalise_currency(code) == expected


def test_usd_conversion_uses_fx_table():
    rm = RiskManager()
    assert rm.get_usd_value(100, "ZEUR") == pytest.approx(108)
    assert rm.get_usd_value(100, "USDT") == pytest.approx(100)
    assert rm.get_usd_value(100, "CAD") == pytest.approx(71)


def test_baseline_is_capped_at_max_capital():
    rm = RiskManager(max_total_capital=170)
    assert rm.check_safety(500) is True
    assert rm.start_balance_usd == 170


def test_kill_switch_trips_at_max_drawdown_and_latches():
    rm = RiskManager(max_total_capital=100)
    rm.check_safety(100)
    assert rm.check_safety(94) is True          # 6% down
    assert rm.check_safety(93.52) is False      # 6.48% down
    assert rm.is_emergency_stop
    assert rm.check_safety(150) is False        # stays stopped


def test_record_trade_counts_fees_rebates_and_wins():
    rm = RiskManager()
    rm.record_trade("buy", 10, 0.04, 1.0)
    rm.record_trade("sell", 10, -0.01, 1.1, pnl_usd=1.0, is_maker=True)
    rm.record_trade("sell", 10, 0.04, 0.9, pnl_usd=-0.5)
    report = rm.get_status_report()
    assert report["total_trades"] == 3
    assert report["fees_paid"] == pytest.approx(0.08)
    assert report["rebates_earned"] == pytest.approx(0.01)
    assert report["net_fees"] == pytest.approx(-0.07)
    assert (report["winning_trades"], report["losing_trades"]) == (1, 1)
    assert report["win_rate_pct"] == pytest.approx(50.0)


def test_win_rate_is_zero_with_no_closed_trades():
    assert RiskManager().get_status_report()["win_rate_pct"] == 0.0
