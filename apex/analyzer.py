"""
Apex analyser: reads a scanner CSV and ranks pairs by how suitable they look for
market making. Its report is what the live worker list in apex.main was chosen from.

The scores are hand-tuned heuristics, not a model fitted to results, and the profit
estimate assumes a 1 bp maker rebate that standard Kraken fee tiers do not pay.

Run from the repository root (uses the newest data/apex_scan_*.csv unless a path is given):
    python -m apex.analyzer [path/to/apex_scan.csv]
"""
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

from apex.paths import DATA_DIR


def calculate_mm_score(hurst, vpin, entropy, spread_bps, volume):
    """
    Market-making friendliness score from 0 to 100:
    Hurst 25 (mean reversion), VPIN 25 (low toxicity), entropy 15 (predictability),
    spread 20 (20-50 bps is the sweet spot) and volume 15 (liquidity).
    """
    score = 0

    if hurst < 0.20:
        score += 25
    elif hurst < 0.35:
        score += 23
    elif hurst < 0.42:
        score += 20
    elif hurst < 0.50:
        score += 10
    elif hurst < 0.58:
        score += 5

    if vpin < 0.2:
        score += 25
    elif vpin < 0.3:
        score += 22
    elif vpin < 0.5:
        score += 18
    elif vpin < 0.7:
        score += 10

    if entropy < 0.3:
        score += 15
    elif entropy < 0.4:
        score += 13
    elif entropy < 0.6:
        score += 9
    elif entropy < 0.75:
        score += 5

    if 20 <= spread_bps <= 50:
        score += 20
    elif 15 <= spread_bps <= 70:
        score += 16
    elif 10 <= spread_bps <= 90:
        score += 10
    elif spread_bps < 8:
        score += 0      # too tight: HFT territory
    elif spread_bps > 150:
        score += 3      # too wide: illiquid
    else:
        score += 8

    if volume > 500_000:
        score += 15
    elif volume > 100_000:
        score += 12
    elif volume > 50_000:
        score += 9
    elif volume > 10_000:
        score += 5
    else:
        score += 1

    return score


def calculate_profit_potential(spread_bps, volume, hurst):
    """
    Rough daily return estimate (%) for a market maker on this pair.

    Assumes half the spread is captured per round trip plus a 1 bp maker rebate, with
    more round trips for faster mean reversion (lower Hurst) and fewer for thin volume.
    """
    if hurst < 0.25:
        base_trades = 20
    elif hurst < 0.35:
        base_trades = 12
    elif hurst < 0.42:
        base_trades = 8
    else:
        base_trades = 4

    if volume < 10_000:
        volume_mult = 0.3
    elif volume < 50_000:
        volume_mult = 0.6
    elif volume < 100_000:
        volume_mult = 0.8
    else:
        volume_mult = 1.0

    maker_rebate_bps = 1
    net_per_trade = (spread_bps / 2 + maker_rebate_bps) / 10_000
    return net_per_trade * base_trades * volume_mult * 100


def latest_scan_file(directory: Path = DATA_DIR) -> Path:
    files = sorted(directory.glob("apex_scan_*.csv"), key=lambda p: p.stat().st_mtime)
    if not files:
        raise FileNotFoundError(f"No apex_scan_*.csv files in {directory}")
    return files[-1]


class ApexAnalyzer:
    """Loads a scanner CSV and produces a ranked opportunity report."""

    def __init__(self, csv_path=None):
        if csv_path is None:
            csv_path = latest_scan_file()
            print(f"[INFO] Using most recent file: {csv_path}")
        self.csv_path = Path(csv_path)
        self.df = pd.read_csv(self.csv_path)
        self._preprocess_data()

    def _preprocess_data(self):
        self.df["timestamp"] = pd.to_datetime(self.df["timestamp"])

        # Rows from the warm-up period have placeholder metrics.
        self.df = self.df[~self.df["mood"].str.contains("WARMING", na=False)].copy()

        for col in ["hurst", "vpin", "entropy", "arb_score", "spread_bps", "kraken_volume", "kraken_price"]:
            self.df[col] = pd.to_numeric(self.df[col], errors="coerce")

        # 24h base volume x price = volume in the quote currency. This equals USD only
        # for USD-quoted pairs; EUR, GBP and crypto-quoted pairs are not converted.
        self.df["volume_usd"] = self.df["kraken_volume"] * self.df["kraken_price"]

        print(f"[INFO] Loaded {len(self.df)} complete data points")
        print(f"[INFO] Date range: {self.df['timestamp'].min()} to {self.df['timestamp'].max()}")
        print(f"[INFO] Unique pairs: {self.df['symbol'].nunique()}")

    def compute_stats(self, min_data_points: int = 10) -> pd.DataFrame:
        """Per-pair averages and scores, sorted by MM score (best first)."""
        rows = []
        for symbol, coin_data in self.df.groupby("symbol"):
            if len(coin_data) < min_data_points:
                continue
            moods = coin_data["mood"].mode()
            stats = {
                "symbol": symbol,
                "hurst_mean": coin_data["hurst"].mean(),
                "hurst_std": coin_data["hurst"].std(),
                "data_points": len(coin_data),
                "vpin_mean": coin_data["vpin"].mean(),
                "entropy_mean": coin_data["entropy"].mean(),
                "spread_mean": coin_data["spread_bps"].mean(),
                "volume_mean": coin_data["volume_usd"].mean(),
                "primary_mood": moods.iloc[0] if len(moods) else "UNKNOWN",
            }
            stats["mm_score"] = calculate_mm_score(
                stats["hurst_mean"], stats["vpin_mean"], stats["entropy_mean"],
                stats["spread_mean"], stats["volume_mean"],
            )
            stats["profit_potential_pct"] = calculate_profit_potential(
                stats["spread_mean"], stats["volume_mean"], stats["hurst_mean"],
            )
            rows.append(stats)

        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows).sort_values("mm_score", ascending=False)

    def generate_report(self, min_data_points: int = 10):
        print("\n" + "=" * 100)
        print("APEX MARKET MAKER OPPORTUNITY REPORT")
        print("=" * 100)

        coin_stats = self.compute_stats(min_data_points)
        if coin_stats.empty:
            max_points = self.df.groupby("symbol").size().max() if len(self.df) else 0
            print(f"\n[WARNING] No pairs have {min_data_points}+ data points yet "
                  f"(current maximum: {max_points}).")
            return None

        print("\nTOP 20 MARKET MAKING OPPORTUNITIES")
        print(f"Minimum data points: {min_data_points} | Pairs analysed: {len(coin_stats)}")
        print("-" * 100)
        for rank, (_, row) in enumerate(coin_stats.head(20).iterrows(), 1):
            print(f"\n#{rank}. {row['symbol']}")
            print(f"   MM score: {row['mm_score']:.0f}/100")
            print(f"   Estimated return: ~{row['profit_potential_pct']:.2f}% per day (heuristic)")
            print(f"   Hurst: {row['hurst_mean']:.3f} +/- {row['hurst_std']:.3f} | "
                  f"VPIN: {row['vpin_mean']:.3f} | Entropy: {row['entropy_mean']:.3f}")
            print(f"   Spread: {row['spread_mean']:.1f} bps | Volume: {row['volume_mean']:,.0f} (quote ccy)")
            print(f"   Primary mood: {row['primary_mood']} | Data points: {int(row['data_points'])}")

        print("\n" + "=" * 100)
        print("CATEGORY BREAKDOWN")
        print("=" * 100)
        bands = [
            ("EXCELLENT (80+)", coin_stats["mm_score"] >= 80, 10),
            ("GOOD (60-79)", (coin_stats["mm_score"] >= 60) & (coin_stats["mm_score"] < 80), 10),
            ("ACCEPTABLE (40-59)", (coin_stats["mm_score"] >= 40) & (coin_stats["mm_score"] < 60), 10),
            ("AVOID (<40)", coin_stats["mm_score"] < 40, 5),
        ]
        for label, mask, limit in bands:
            subset = coin_stats[mask]
            print(f"\n{label}: {len(subset)} pairs")
            if len(subset):
                print(f"  {', '.join(subset['symbol'].head(limit))}")

        print("\n" + "=" * 100)
        print("RISK ANALYSIS")
        print("=" * 100)
        risks = [
            ("HIGH TOXIC FLOW (VPIN > 0.7)", coin_stats["vpin_mean"] > 0.7),
            ("TRENDING (Hurst > 0.58)", coin_stats["hurst_mean"] > 0.58),
            ("CHAOTIC (Entropy > 0.8)", coin_stats["entropy_mean"] > 0.8),
        ]
        for label, mask in risks:
            subset = coin_stats[mask]
            print(f"\n{label}: {len(subset)} pairs")
            if len(subset):
                print(f"  {', '.join(subset['symbol'].head(10))}")

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        output_file = DATA_DIR / f"apex_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        coin_stats.to_csv(output_file, index=False)
        print(f"\n[EXPORT] Full analysis saved to: {output_file}")
        return coin_stats


def main():
    try:
        analyzer = ApexAnalyzer(sys.argv[1] if len(sys.argv) > 1 else None)
        analyzer.generate_report(min_data_points=10)
    except FileNotFoundError as e:
        print(f"[ERROR] {e}")
        print("[INFO] Run the scanner first: python -m apex.scanner")
        sys.exit(1)


if __name__ == "__main__":
    main()
