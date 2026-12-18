"""
Apex scanner: polls Kraken tickers for every watched pair, keeps a rolling price
history per pair and classifies each market into a regime the trading workers read.

Every scan appends one row per pair to data/apex_scan_<timestamp>.csv. The workers in
apex.harvester read the latest row for their pair and stop quoting if the file goes stale.

Uses public market data only (Kraken, plus Hyperliquid for a price comparison), so no
API key is needed.

Run from the repository root:
    python -m apex.scanner
"""
import asyncio
import csv
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import ccxt.async_support as ccxt
import numpy as np
from tabulate import tabulate

from apex.paths import DATA_DIR, LOG_DIR

logger = logging.getLogger("ApexScanner")

PAIRS_FILE = Path(__file__).resolve().parent / "pairs.txt"

CSV_HEADER = [
    "timestamp", "symbol", "hurst", "vpin", "entropy", "arb_score", "arb_pct", "mood",
    "kraken_price", "hl_price", "kraken_volume", "spread_bps",
]

# Hyperliquid spot is quoted in USDC, so a price gap is only meaningful for USD-quoted pairs.
USD_QUOTES = {"USD", "USDC", "USDT"}

# Regime thresholds.
HURST_MEAN_REVERTING = 0.42
HURST_TRENDING = 0.58
VPIN_TOXIC = 0.80
VPIN_SAFE = 0.50
ENTROPY_CHAOTIC = 0.85
MIN_SPREAD_BPS = 5.0   # tighter than this is left to HFT firms


# ---------------------------------------------------------------------------
# Metrics (pure functions)
# ---------------------------------------------------------------------------

def calculate_hurst(series: List[float], min_points: int = 30) -> float:
    """
    Hurst exponent from how the spread of lagged differences grows with the lag.

    Fits log(sqrt(std(x[t+lag] - x[t]))) against log(lag); twice the slope is H.
    H < 0.5 suggests mean reversion, H > 0.5 trending. Returns 0.5 when there is
    not enough data.
    """
    if len(series) < min_points:
        return 0.5
    try:
        values = np.asarray(series, dtype=float)
        log_lags, log_tau = [], []
        for lag in range(2, min(20, len(values) // 2)):
            std = np.std(values[lag:] - values[:-lag])
            if std > 0:
                log_lags.append(np.log(lag))
                log_tau.append(np.log(np.sqrt(std)))

        log_lags, log_tau = np.array(log_lags), np.array(log_tau)
        valid = np.isfinite(log_lags) & np.isfinite(log_tau)
        if valid.sum() < 5:
            return 0.5

        slope = np.polyfit(log_lags[valid], log_tau[valid], 1)[0]
        return float(np.clip(slope * 2.0, 0.0, 1.0))
    except Exception as e:
        logger.debug(f"Hurst calculation error: {e}")
        return 0.5


def calculate_vpin(prices: List[float], volumes: List[float], min_points: int = 20,
                   window: int = 50) -> float:
    """
    Order-flow imbalance in the spirit of VPIN, over the last `window` samples.

    Volume on up-ticks counts as buying and on down-ticks as selling; the result is
    |buy - sell| / (buy + sell), from 0 (balanced) to 1 (one-sided).
    """
    if len(prices) < min_points or len(volumes) < min_points:
        return 0.0
    recent_prices = prices[-window:]
    recent_volumes = volumes[-window:]
    price_changes = np.diff(recent_prices)

    buy_volume = sum(recent_volumes[i + 1] for i, pc in enumerate(price_changes) if pc > 0)
    sell_volume = sum(recent_volumes[i + 1] for i, pc in enumerate(price_changes) if pc < 0)
    total = buy_volume + sell_volume
    if total == 0:
        return 0.0
    return float(np.clip(abs(buy_volume - sell_volume) / total, 0.0, 1.0))


def calculate_entropy(prices: List[float], min_points: int = 20, bins: int = 10) -> float:
    """
    Shannon entropy of the log-return distribution (10-bin histogram), normalised to [0, 1].
    Higher means less predictable price moves. Returns 0.5 when there is not enough data.
    """
    if len(prices) < min_points:
        return 0.5
    try:
        returns = np.diff(np.log(np.asarray(prices, dtype=float)))
        returns = returns[np.isfinite(returns)]
        if len(returns) < 10:
            return 0.5

        hist, _ = np.histogram(returns, bins=bins)
        probs = hist / hist.sum()
        probs = probs[probs > 0]
        entropy = -np.sum(probs * np.log2(probs)) / np.log2(bins)
        return float(np.clip(entropy, 0.0, 1.0)) + 0.0   # + 0.0 turns -0.0 into 0.0
    except Exception as e:
        logger.debug(f"Entropy calculation error: {e}")
        return 0.5


def classify_regime(hurst: float, vpin: float, entropy: float) -> str:
    """
    Map the three metrics to a trading mood, checked in priority order:
    BUNKER (chaotic or toxic flow: do not quote), GHOST (trending),
    HARVESTER (mean-reverting and calm: best for market making), otherwise CAUTIOUS.
    """
    if entropy > ENTROPY_CHAOTIC or vpin > VPIN_TOXIC:
        return "BUNKER"
    if hurst > HURST_TRENDING:
        return "GHOST"
    if hurst < HURST_MEAN_REVERTING and vpin < VPIN_SAFE:
        return "HARVESTER"
    return "CAUTIOUS"


def calculate_arb_score(kraken_price: float, hl_price: Optional[float],
                        kraken_volume: float) -> tuple:
    """
    Score a Kraken vs Hyperliquid price gap, weighted by log10 of Kraken volume.
    Returns (score, gap string such as '+0.125%'), or (0.0, 'N/A') when there is no comparison.
    """
    if not hl_price or not kraken_price or kraken_volume < 100:
        return 0.0, "N/A"
    gap_pct = (hl_price - kraken_price) / kraken_price * 100
    score = abs(gap_pct) * np.log10(kraken_volume) / 10
    return float(score), f"{gap_pct:+.3f}%"


def load_pairs(path: Path = PAIRS_FILE) -> List[str]:
    """Read the watch list, skipping comments and duplicates but keeping order."""
    pairs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in pairs:
            pairs.append(line)
    return pairs


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

class ApexScanner:
    """
    Batched, rate-limited scanner with per-pair warm-up, CSV logging and regime detection.
    """

    def __init__(self, target_pairs: List[str], batch_size: int = 15,
                 scan_interval: int = 10, batch_delay: float = 3.0):
        # A pair listed twice would get two samples per scan and skew its metrics.
        self.target_pairs = list(dict.fromkeys(target_pairs))
        self.batch_size = batch_size
        self.scan_interval = scan_interval
        self.batch_delay = batch_delay

        self.exchanges = {
            "kraken": ccxt.kraken({"enableRateLimit": True}),
            "hyperliquid": ccxt.hyperliquid({"enableRateLimit": True}),
        }

        self.history = {s: {"prices": [], "volumes": [], "timestamps": []} for s in self.target_pairs}
        self.warmup_threshold = 20
        self.max_history = 100

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = DATA_DIR / f"apex_scan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        self._init_log_file()

        self.scan_count = 0
        self.error_count = 0

    async def __aenter__(self):
        try:
            await self.exchanges["hyperliquid"].load_markets()
            logger.info("[OK] Exchanges initialised")
        except Exception as e:
            logger.error(f"Failed to initialise exchanges: {e}")
        return self

    async def __aexit__(self, *args):
        for name, exchange in self.exchanges.items():
            try:
                await exchange.close()
                logger.info(f"Closed {name} connection")
            except Exception as e:
                logger.error(f"Error closing {name}: {e}")

    def _init_log_file(self):
        try:
            with open(self.log_file, "x", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(CSV_HEADER)
            logger.info(f"[LOG] Created {self.log_file.name}")
        except FileExistsError:
            logger.info(f"[LOG] Appending to {self.log_file.name}")

    def log_result(self, result: Dict):
        """Append one scan result to the CSV."""
        try:
            with open(self.log_file, "a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([
                    datetime.now().isoformat(),
                    result.get("symbol", ""),
                    f"{result.get('hurst', 0):.4f}",
                    f"{result.get('vpin', 0):.4f}",
                    f"{result.get('entropy', 0):.4f}",
                    f"{result.get('arb_score', 0):.2f}",
                    f"{result.get('arb_pct', 0):.3f}",
                    result.get("mood", "UNKNOWN"),
                    f"{result.get('kraken_price', 0):.6f}",
                    f"{result.get('hl_price', 0):.6f}",
                    f"{result.get('kraken_volume', 0):.2f}",
                    f"{result.get('spread_bps', 0):.2f}",
                ])
        except Exception as e:
            logger.error(f"CSV logging error: {e}")

    def get_conductor_mood(self, symbol: str) -> tuple:
        """Return (mood, hurst, vpin, entropy) for a pair, or a WARMING mood until enough samples."""
        prices = self.history[symbol]["prices"]
        volumes = self.history[symbol]["volumes"]
        if len(prices) < self.warmup_threshold:
            return f"WARMING ({len(prices)}/{self.warmup_threshold})", 0.5, 0.0, 0.5

        h = calculate_hurst(prices)
        v = calculate_vpin(prices, volumes, min_points=self.warmup_threshold)
        e = calculate_entropy(prices, min_points=self.warmup_threshold)
        return classify_regime(h, v, e), h, v, e

    async def fetch_hyperliquid_price(self, symbol: str) -> Optional[float]:
        """Hyperliquid price for the same base asset, trying the symbol formats it uses."""
        base = symbol.split("/")[0]
        for hl_symbol in (f"{base}/USDC", f"{base}-USDC", base):
            try:
                ticker = await self.exchanges["hyperliquid"].fetch_ticker(hl_symbol)
                return ticker["last"]
            except Exception:
                continue
        return None

    def _record_sample(self, symbol: str, price: float, volume: float):
        h = self.history[symbol]
        h["prices"].append(price)
        h["volumes"].append(volume)
        h["timestamps"].append(time.time())
        if len(h["prices"]) > self.max_history:
            for key in ("prices", "volumes", "timestamps"):
                h[key].pop(0)

    async def scan_single_coin(self, symbol: str) -> Optional[Dict]:
        """Scan one pair. Returns the metrics dict, or None if skipped or on error."""
        try:
            k_ticker = await self.exchanges["kraken"].fetch_ticker(symbol)
            kraken_price = k_ticker["last"]
            kraken_volume = k_ticker.get("baseVolume") or 0
            self._record_sample(symbol, kraken_price, kraken_volume)

            mood, hurst, vpin, entropy = self.get_conductor_mood(symbol)

            hl_price = None
            if symbol.split("/")[1] in USD_QUOTES:
                hl_price = await self.fetch_hyperliquid_price(symbol)
            arb_score, arb_pct_str = calculate_arb_score(kraken_price, hl_price, kraken_volume)

            spread_bps = (k_ticker["ask"] - k_ticker["bid"]) / kraken_price * 10000
            if spread_bps < MIN_SPREAD_BPS:
                logger.debug(f"Skipping {symbol}: spread too tight ({spread_bps:.1f} bps)")
                return None

            result = {
                "symbol": symbol,
                "hurst": hurst,
                "vpin": vpin,
                "entropy": entropy,
                "arb_score": arb_score,
                "arb_pct": float(arb_pct_str.rstrip("%")) if arb_pct_str != "N/A" else 0,
                "arb_pct_str": arb_pct_str,
                "mood": mood,
                "kraken_price": kraken_price,
                "hl_price": hl_price or 0,
                "kraken_volume": kraken_volume,
                "spread_bps": spread_bps,
            }
            self.log_result(result)
            return result
        except Exception as e:
            logger.debug(f"Error scanning {symbol}: {e}")
            self.error_count += 1
            return None

    async def scan_market_batched(self):
        """Scan all pairs forever, in concurrent batches with a pause between batches."""
        total_batches = (len(self.target_pairs) + self.batch_size - 1) // self.batch_size
        logger.info(f"[START] Batched scan of {len(self.target_pairs)} pairs")
        logger.info(f"[CONFIG] Batch size: {self.batch_size} | Interval: {self.scan_interval}s")

        while True:
            self.scan_count += 1
            all_results = []
            for i in range(0, len(self.target_pairs), self.batch_size):
                batch = self.target_pairs[i:i + self.batch_size]
                logger.info(f"[BATCH {i // self.batch_size + 1}/{total_batches}] Processing...")
                batch_results = await asyncio.gather(
                    *(self.scan_single_coin(s) for s in batch), return_exceptions=True
                )
                all_results.extend(r for r in batch_results if isinstance(r, dict))
                if i + self.batch_size < len(self.target_pairs):
                    await asyncio.sleep(self.batch_delay)

            self.display_results(all_results)
            logger.info(f"[WAIT] Next scan in {self.scan_interval}s...")
            await asyncio.sleep(self.scan_interval)

    def display_results(self, results: List[Dict], top_n: int = 25):
        """Redraw the terminal with the top pairs by arbitrage score."""
        if not results:
            # Per-pair errors are logged at debug level; surface the running total here.
            logger.warning(f"No valid results this scan (errors so far: {self.error_count})")
            return

        ranked = sorted(results, key=lambda r: r.get("arb_score", 0), reverse=True)[:top_n]
        table = [
            [r["symbol"], f"{r['hurst']:.3f}", f"{r['vpin']:.3f}", f"{r['entropy']:.3f}",
             f"{r['arb_score']:.2f}", r["arb_pct_str"], f"{r['spread_bps']:.1f}", r["mood"]]
            for r in ranked
        ]

        print("\033c", end="")
        print("=" * 120)
        print(f"APEX SCANNER - Scan #{self.scan_count} | {datetime.now().strftime('%H:%M:%S')}")
        print(f"Showing top {len(table)}/{len(results)} pairs | Errors: {self.error_count}")
        print("=" * 120)
        print(tabulate(
            table,
            headers=["Symbol", "Hurst", "VPIN", "Entropy", "Arb Score", "Arb %", "Spread(bps)", "MOOD"],
            tablefmt="fancy_grid",
        ))
        print("\nREGIME GUIDE:")
        print("  Hurst: <0.42 mean-reverting (MM friendly) | >0.58 trending | between: neutral")
        print("  VPIN: >0.8 toxic flow (BUNKER) | <0.5 safe to provide liquidity")
        print("  Arb score: |Kraken vs Hyperliquid gap| x log10(volume) / 10 (USD-quoted pairs only)")
        print(f"\nData logged to: {self.log_file}")


def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / "apex_scanner.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


async def main():
    pairs = load_pairs()
    logger.info(f"[INIT] Scanner with {len(pairs)} pairs")
    try:
        async with ApexScanner(pairs, batch_size=15) as scanner:
            await scanner.scan_market_batched()
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")   # the table uses box-drawing characters
    setup_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("[STOP] Scanner stopped by user")
