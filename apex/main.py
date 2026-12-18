"""
Apex live entry point: connects to Kraken, starts one HarvesterWorker per target pair
sharing a single RiskManager, and on shutdown cancels every order and (optionally)
market-sells the traded coins.

Requires the scanner to be running in another terminal (python -m apex.scanner) and a
Kraken API key in .env with query and trade permissions only. Never enable withdrawals.

Run from the repository root:
    python -m apex.main
"""
import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

import ccxt.async_support as ccxt
from dotenv import load_dotenv

from apex.analyzer import latest_scan_file
from apex.harvester import HarvesterWorker
from apex.paths import LOG_DIR, PROJECT_ROOT
from apex.risk_manager import RiskManager

TOTAL_CAPITAL_USD = 170   # cap used as the drawdown baseline
MAX_POSITION_USD = 25     # per coin

# Chosen from the analyser's ranking of the January 2026 scan.
TARGET_COINS = [
    "PONKE/USD",
    "STORJ/USD",
    "AIOZ/USD",
    "SNEK/USD",
    "MOVR/USD",
    "GARI/USD",
    "NPC/USD",
]

# On shutdown, market-sell the full balance of every traded coin. Note that this includes
# any of those coins held before the bot started.
CLOSE_POSITIONS_ON_EXIT = True

logger = logging.getLogger("ApexMain")


def setup_logging() -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"apex_live_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    return log_path


def load_credentials():
    """Read the Kraken key pair from the environment (or .env). Exits if either is missing."""
    load_dotenv(PROJECT_ROOT / ".env")
    api_key = os.getenv("KRAKEN_API_KEY")
    api_secret = os.getenv("KRAKEN_API_SECRET")
    if not api_key or not api_secret:
        logger.error("KRAKEN_API_KEY and KRAKEN_API_SECRET must be set (copy .env.example to .env).")
        sys.exit(1)
    return api_key, api_secret


def resolve_scanner_csv() -> Path:
    """APEX_SCANNER_CSV if set, otherwise the newest data/apex_scan_*.csv."""
    configured = os.getenv("APEX_SCANNER_CSV")
    return Path(configured) if configured else latest_scan_file()


async def close_positions(kraken, symbols):
    logger.info("Closing all positions...")
    try:
        balance = await kraken.fetch_balance()
    except Exception as e:
        logger.error(f"Could not fetch balance to close positions: {e}")
        return

    for symbol in symbols:
        base = symbol.split("/")[0]
        try:
            amount = balance["total"].get(base, 0) or 0
            if amount > 0:
                ticker = await kraken.fetch_ticker(symbol)
                mid = (ticker["bid"] + ticker["ask"]) / 2
                await kraken.create_market_sell_order(symbol, amount)
                logger.info(f"   Sold {amount:.4f} {base} (~${amount * mid:.2f})")
        except Exception as e:
            logger.error(f"   Failed to close {symbol}: {e}")


async def main(log_path: Path):
    logger.info("=" * 80)
    logger.info("APEX HARVESTER - LIVE MULTI-COIN RUN")
    logger.info("=" * 80)

    api_key, api_secret = load_credentials()

    try:
        scanner_csv = resolve_scanner_csv()
    except FileNotFoundError as e:
        logger.error(f"{e}. Start the scanner first: python -m apex.scanner")
        return
    if not scanner_csv.exists():
        logger.error(f"Scanner CSV not found: {scanner_csv}")
        return
    logger.info(f"Scanner CSV: {scanner_csv.name}")

    logger.info("Connecting to Kraken...")
    kraken = ccxt.kraken({
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "options": {"defaultType": "spot", "adjustForTimeDifference": True},
    })

    try:
        await kraken.load_markets()
        logger.info(f"Kraken connected ({len(kraken.markets)} markets)")
    except Exception as e:
        logger.error(f"Kraken connection failed: {e}")
        await kraken.close()
        return

    rm = RiskManager(max_total_capital=TOTAL_CAPITAL_USD, max_pos_usd=MAX_POSITION_USD)

    valid_coins = [c for c in TARGET_COINS if c in kraken.markets]
    for coin in TARGET_COINS:
        if coin in kraken.markets:
            logger.info(f"{coin} validated")
        else:
            logger.warning(f"{coin} not found on Kraken, skipping")
    if not valid_coins:
        logger.error("No valid coins to trade")
        await kraken.close()
        return

    logger.info(f"Trading {len(valid_coins)} coins: {', '.join(valid_coins)}")
    workers = [HarvesterWorker(kraken, coin, rm, scanner_csv) for coin in valid_coins]

    logger.info("STARTING WORKERS (Ctrl+C to stop)")
    try:
        await asyncio.gather(*(w.harvest_loop() for w in workers))
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Interrupted - stopping gracefully...")
        rm.is_emergency_stop = True
    finally:
        logger.info("Cancelling all orders...")
        for symbol in valid_coins:
            try:
                await kraken.cancel_all_orders(symbol)
                logger.info(f"   {symbol} orders cancelled")
            except Exception as e:
                logger.warning(f"   {symbol} cancel failed: {e}")

        if CLOSE_POSITIONS_ON_EXIT:
            await close_positions(kraken, valid_coins)

        await kraken.close()

        stats = rm.get_status_report()
        logger.info("=" * 80)
        logger.info("FINAL STATISTICS")
        logger.info("=" * 80)
        logger.info(f"Total trades: {stats['total_trades']}")
        logger.info(f"Winning trades: {stats['winning_trades']}")
        logger.info(f"Losing trades: {stats['losing_trades']}")
        logger.info(f"Win rate: {stats['win_rate_pct']:.1f}%")
        logger.info(f"Rebates earned: ${stats['rebates_earned']:.2f}")
        logger.info(f"Fees paid: ${stats['fees_paid']:.2f}")
        logger.info(f"Net fees: ${stats['net_fees']:.2f}")
        logger.info("=" * 80)
        logger.info(f"Full log saved to: {log_path}")


if __name__ == "__main__":
    path = setup_logging()
    try:
        asyncio.run(main(path))
    except KeyboardInterrupt:
        pass
