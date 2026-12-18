import numpy as np
import pytest

from apex.scanner import (
    ApexScanner,
    calculate_arb_score,
    calculate_entropy,
    calculate_hurst,
    calculate_vpin,
    classify_regime,
    load_pairs,
)


def test_hurst_needs_enough_data():
    assert calculate_hurst([1.0] * 10) == 0.5


def test_hurst_flat_series_is_neutral():
    assert calculate_hurst([1.0] * 100) == 0.5


def test_hurst_separates_noise_from_persistent_series():
    rng = np.random.default_rng(1)
    noise = list(100 + rng.normal(0, 1, 100))                         # mean-reverting
    persistent = list(100 + np.cumsum(np.cumsum(rng.normal(0, 1, 100))))  # strongly trending
    assert calculate_hurst(noise) < 0.42
    assert calculate_hurst(persistent) > 0.58


def test_vpin_one_sided_flow_is_one():
    prices = list(range(1, 31))       # every tick up
    volumes = [10.0] * 30
    assert calculate_vpin(prices, volumes) == pytest.approx(1.0)


def test_vpin_balanced_flow_is_zero():
    prices = [1, 2] * 15              # alternating up and down ticks
    volumes = [10.0] * 30
    assert calculate_vpin(prices, volumes) == pytest.approx(0.0, abs=0.05)


def test_vpin_warm_up_returns_zero():
    assert calculate_vpin([1, 2, 3], [1, 1, 1]) == 0.0


def test_entropy_bounds():
    rng = np.random.default_rng(2)
    two_state = [100.0, 101.0] * 25        # returns take only two values
    random_prices = list(100 * np.exp(np.cumsum(rng.uniform(-0.01, 0.01, 500))))
    assert calculate_entropy(two_state) == pytest.approx(1 / np.log2(10), abs=1e-3)
    assert 0.8 < calculate_entropy(random_prices) <= 1.0
    assert calculate_entropy([1.0] * 5) == 0.5


def test_entropy_never_negative_zero():
    value = calculate_entropy([1.0] * 50)
    assert str(value) == "0.0"


@pytest.mark.parametrize("h, v, e, mood", [
    (0.30, 0.10, 0.90, "BUNKER"),     # chaotic
    (0.30, 0.85, 0.20, "BUNKER"),     # toxic flow
    (0.70, 0.10, 0.20, "GHOST"),      # trending
    (0.30, 0.10, 0.20, "HARVESTER"),  # mean-reverting, calm
    (0.30, 0.60, 0.20, "CAUTIOUS"),   # mean-reverting but some toxicity
    (0.50, 0.10, 0.20, "CAUTIOUS"),   # neutral
])
def test_classify_regime(h, v, e, mood):
    assert classify_regime(h, v, e) == mood


def test_arb_score_without_comparison_price():
    assert calculate_arb_score(1.0, None, 10_000) == (0.0, "N/A")
    assert calculate_arb_score(1.0, 1.01, 50) == (0.0, "N/A")


def test_arb_score_weights_gap_by_volume():
    score, pct = calculate_arb_score(1.00, 1.01, 10_000)
    assert pct == "+1.000%"
    assert score == pytest.approx(1.0 * 4 / 10)


def test_load_pairs_skips_comments_and_duplicates(tmp_path):
    f = tmp_path / "pairs.txt"
    f.write_text("# header\nAAA/USD\nBBB/EUR  # note\n\nAAA/USD\n")
    assert load_pairs(f) == ["AAA/USD", "BBB/EUR"]


def test_bundled_pair_list_has_no_duplicates():
    pairs = load_pairs()
    assert len(pairs) == len(set(pairs)) == 208


def test_scanner_deduplicates_targets(tmp_path, monkeypatch):
    monkeypatch.setattr("apex.scanner.DATA_DIR", tmp_path)
    scanner = ApexScanner(["AAA/USD", "AAA/USD", "BBB/USD"])
    assert scanner.target_pairs == ["AAA/USD", "BBB/USD"]
    assert scanner.log_file.parent == tmp_path
