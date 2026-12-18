import pandas as pd
import pytest

from apex.analyzer import ApexAnalyzer, calculate_mm_score, calculate_profit_potential


def test_ideal_market_scores_100():
    assert calculate_mm_score(hurst=0.1, vpin=0.1, entropy=0.2, spread_bps=30, volume=1_000_000) == 100


def test_worst_market_scores_low():
    assert calculate_mm_score(hurst=0.9, vpin=0.9, entropy=0.9, spread_bps=5, volume=100) == 1


def test_profit_potential_formula():
    # 8 round trips x (20 bps / 2 + 1 bp rebate) = 88 bps = 0.88%
    assert calculate_profit_potential(spread_bps=20, volume=200_000, hurst=0.40) == pytest.approx(0.88)


def test_analyzer_ranks_sample_scan(tmp_path):
    rows = []
    for i in range(12):
        rows.append(["2026-01-06T10:00:00", "GOOD/USD", 0.3, 0.1, 0.2, 0, 0, "HARVESTER", 1.0, 0, 200_000, 30])
        rows.append(["2026-01-06T10:00:00", "BAD/USD", 0.7, 0.9, 0.9, 0, 0, "BUNKER", 1.0, 0, 100, 3])
    rows.append(["2026-01-06T10:00:00", "GOOD/USD", 0.5, 0, 0.5, 0, 0, "WARMING (1/20)", 1.0, 0, 1, 1])
    csv = tmp_path / "apex_scan_test.csv"
    pd.DataFrame(rows, columns=[
        "timestamp", "symbol", "hurst", "vpin", "entropy", "arb_score", "arb_pct", "mood",
        "kraken_price", "hl_price", "kraken_volume", "spread_bps",
    ]).to_csv(csv, index=False)

    stats = ApexAnalyzer(csv).compute_stats(min_data_points=10)
    assert stats["symbol"].tolist() == ["GOOD/USD", "BAD/USD"]
    assert stats.iloc[0]["data_points"] == 12          # warm-up row dropped
