import pytest

from apex.harvester import apply_fill, compute_quotes


def test_cost_basis_weighted_average():
    qty, avg, pnl = apply_fill(0.0, 0.0, "buy", 10, 1.0)
    qty, avg, pnl = apply_fill(qty, avg, "buy", 10, 2.0)
    assert (qty, avg, pnl) == (20, pytest.approx(1.5), 0.0)


def test_sell_realises_pnl_against_average_cost():
    qty, avg, pnl = apply_fill(20, 1.5, "sell", 5, 2.0)
    assert qty == 15
    assert avg == pytest.approx(1.5)
    assert pnl == pytest.approx(2.5)


def test_selling_untracked_coins_realises_no_pnl():
    # Coins held before the bot started have no cost basis and must not count as profit.
    assert apply_fill(0.0, 0.0, "sell", 100, 2.0) == (0.0, 0.0, 0.0)


def test_sell_larger_than_tracked_only_matches_tracked_part():
    qty, avg, pnl = apply_fill(10, 1.0, "sell", 25, 1.2)
    assert (qty, avg) == (0.0, 0.0)
    assert pnl == pytest.approx(2.0)


def test_quotes_neutral_at_half_the_cap():
    bid, ask, res = compute_quotes(mid=100, best_bid=99.5, best_ask=100.5,
                                   position_usd=12.5, max_pos_usd=25)
    assert res == pytest.approx(100)
    assert bid == pytest.approx(99.51)       # pennied: best bid + 1 bp of mid
    assert ask == pytest.approx(100.49)      # pennied: best ask - 1 bp of mid


def test_full_inventory_lowers_reservation_price():
    flat = compute_quotes(100, 99.5, 100.5, position_usd=0, max_pos_usd=25)
    full = compute_quotes(100, 99.5, 100.5, position_usd=25, max_pos_usd=25)
    assert flat[2] == pytest.approx(100.5)
    assert full[2] == pytest.approx(99.5)
    assert full[2] < flat[2]


def test_quotes_keep_minimum_edge_from_reservation_price():
    # Very tight book: pennying would cross the reservation price, so the edge wins.
    bid, ask, res = compute_quotes(100, 99.99, 100.01, position_usd=12.5, max_pos_usd=25)
    assert bid == pytest.approx(res * 0.999)
    assert ask == pytest.approx(res * 1.001)
    assert bid < ask
