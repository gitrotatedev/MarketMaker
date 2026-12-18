"""
Apex harvester: one asynchronous trading worker per pair.

Each cycle (about every 8 seconds) a worker:
 1. fetches balance and ticker concurrently;
 2. reads the scanner's latest regime for its pair (treating a stale file as BUNKER);
 3. asks the shared RiskManager whether trading may continue;
 4. in BUNKER mode, or if VPIN > 0.8, cancels its orders and waits;
 5. records any new fills;
 6. computes an inventory-skewed reservation price and pennies the best bid/ask;
 7. cancels its old orders and places new post-only limit orders.
"""
import asyncio
import logging
import os
import time

import pandas as pd

logger = logging.getLogger("ApexHarvester")

CYCLE_SECONDS = 8
ERROR_BACKOFF_SECONDS = 10
BUNKER_PAUSE_SECONDS = 15
STALE_CSV_SECONDS = 90
VPIN_BUNKER = 0.8

BUY_LIMIT_FRACTION = 0.85      # stop bidding above 85% of the per-coin cap
ORDER_FRACTION = 0.20          # each order is 20% of the per-coin cap (or the exchange minimum)
SKEW_PER_UNIT = 0.01           # reservation price moves 1% per 100% of the cap away from neutral
TARGET_INVENTORY_RATIO = 0.5   # neutral point: half the per-coin cap
TICK_FRACTION = 0.0001         # 1 bp used as the pennying increment
MIN_EDGE = 0.001               # quotes stay at least 0.1% either side of the reservation price


def compute_quotes(mid, best_bid, best_ask, position_usd, max_pos_usd):
    """
    Return (bid, ask, reservation_price).

    The reservation price is the mid shifted against inventory: below the neutral point
    it sits above mid (keen to buy), above it below mid (keen to sell). Each quote then
    pennies the best price by one tick, but never comes closer than MIN_EDGE to the
    reservation price.
    """
    inv_ratio = position_usd / max_pos_usd if max_pos_usd > 0 else 0
    skew = (inv_ratio - TARGET_INVENTORY_RATIO) * SKEW_PER_UNIT
    res_price = mid * (1 - skew)

    tick = mid * TICK_FRACTION
    bid = min(best_bid + tick, res_price * (1 - MIN_EDGE))
    ask = max(best_ask - tick, res_price * (1 + MIN_EDGE))
    return bid, ask, res_price


def apply_fill(tracked_qty, avg_price, side, amount, price):
    """
    Update the cost basis of coins this worker has bought, and return
    (tracked_qty, avg_price, realised_pnl).

    P&L is only realised on the part of a sell that is matched to tracked buys, so
    coins already held before the bot started are never treated as free.
    """
    pnl = 0.0
    if side == "buy":
        total_cost = tracked_qty * avg_price + amount * price
        tracked_qty += amount
        avg_price = total_cost / tracked_qty if tracked_qty > 0 else 0.0
    elif side == "sell":
        matched = min(amount, tracked_qty)
        if matched > 0:
            pnl = (price - avg_price) * matched
        tracked_qty -= matched
        if tracked_qty <= 0:
            tracked_qty, avg_price = 0.0, 0.0
    return tracked_qty, avg_price, pnl


class HarvesterWorker:
    """Market-making worker for a single pair."""

    def __init__(self, exchange, symbol: str, risk_manager, scanner_csv):
        self.exchange = exchange
        self.symbol = symbol
        self.rm = risk_manager
        self.csv_path = scanner_csv
        self.base_asset, self.quote_asset = symbol.split("/")

        self.inventory = 0.0         # base balance on the exchange
        self.tracked_qty = 0.0       # coins bought by this worker (for cost basis)
        self.avg_buy_price = 0.0
        self.last_mid = 0.0
        self.last_check_time = 0

        self.market = None
        self.min_order_usd = 10.0

    async def initialize(self) -> bool:
        """Load market limits for the pair."""
        self.market = self.exchange.markets.get(self.symbol)
        if not self.market:
            logger.error(f"{self.symbol} not found in Kraken markets")
            return False

        min_cost = (self.market.get("limits", {}).get("cost") or {}).get("min")
        if min_cost:
            self.min_order_usd = max(10.0, min_cost)

        logger.info(f"{self.symbol} ready (min: ${self.min_order_usd})")
        return True

    async def get_regime(self) -> tuple:
        """
        Return (mood, vpin, hurst) for this pair from the scanner CSV.
        A file older than STALE_CSV_SECONDS means the scanner has stopped: report BUNKER.
        """
        try:
            csv_age = time.time() - os.path.getmtime(self.csv_path)
            if csv_age > STALE_CSV_SECONDS:
                logger.warning(f"{self.symbol}: CSV stale ({csv_age:.0f}s)")
                return "BUNKER", 1.0, 0.5

            # Retry once: on Windows the scanner may hold the file while appending.
            for attempt in range(2):
                try:
                    df = await asyncio.to_thread(pd.read_csv, self.csv_path)
                    break
                except PermissionError:
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                    else:
                        raise

            cols = {c.lower(): c for c in df.columns}
            mask = df[cols.get("symbol", "symbol")].str.upper() == self.symbol.upper()
            if not mask.any():
                logger.warning(f"{self.symbol} not in scanner output")
                return "CAUTIOUS", 0.5, 0.5

            row = df[mask].iloc[-1]
            return (
                str(row[cols.get("mood", "mood")]).strip(),
                float(row[cols.get("vpin", "vpin")]),
                float(row[cols.get("hurst", "hurst")]),
            )
        except Exception as e:
            logger.error(f"Regime error {self.symbol}: {e}")
            return "CAUTIOUS", 0.5, 0.5

    def get_position_value(self, balance: dict, mid_price: float) -> tuple:
        """Return (base balance, position value in USD, quote balance in USD)."""
        base_bal = balance["total"].get(self.base_asset, 0.0) or 0.0
        quote_bal = balance["total"].get(self.quote_asset, 0.0) or 0.0
        return base_bal, base_bal * mid_price, self.rm.get_usd_value(quote_bal, self.quote_asset)

    async def check_fills(self):
        """Fetch recent trades and record any newer than the last one seen."""
        try:
            trades = await self.exchange.fetch_my_trades(self.symbol, limit=20)
            for trade in trades:
                if trade["timestamp"] <= self.last_check_time:
                    continue
                side, amount, price = trade["side"], trade["amount"], trade["price"]
                fee = (trade.get("fee") or {}).get("cost") or 0.0
                is_maker = trade.get("takerOrMaker") == "maker"

                self.tracked_qty, self.avg_buy_price, pnl = apply_fill(
                    self.tracked_qty, self.avg_buy_price, side, amount, price
                )
                logger.info(f"FILL: {side.upper()} {amount:.4f} {self.base_asset} @ ${price:.4f}")
                self.rm.record_trade(side, amount * price, fee, price, pnl, is_maker)
                self.last_check_time = trade["timestamp"]
        except Exception as e:
            logger.debug(f"Fill check failed for {self.symbol}: {e}")

    async def harvest_loop(self):
        """Main trading loop; runs until the shared emergency stop is set."""
        logger.info(f"{self.symbol} worker starting")
        if not await self.initialize():
            return

        self.last_check_time = int(time.time() * 1000)
        params = {"postOnly": True}   # maker-only: Kraken rejects the order if it would take

        while not self.rm.is_emergency_stop:
            try:
                balance, ticker = await asyncio.gather(
                    self.exchange.fetch_balance(),
                    self.exchange.fetch_ticker(self.symbol),
                )
                mood, vpin, _hurst = await self.get_regime()

                mid = (ticker["bid"] + ticker["ask"]) / 2
                spread_bps = (ticker["ask"] - ticker["bid"]) / mid * 10000

                self.inventory, position_usd, quote_usd = self.get_position_value(balance, mid)
                if not self.rm.check_safety(position_usd + quote_usd):
                    logger.critical(f"{self.symbol}: emergency stop")
                    await self.exchange.cancel_all_orders(self.symbol)
                    break

                if "BUNKER" in mood or vpin > VPIN_BUNKER:
                    logger.warning(f"{self.symbol} BUNKER (VPIN {vpin:.2f})")
                    await self.exchange.cancel_all_orders(self.symbol)
                    await asyncio.sleep(BUNKER_PAUSE_SECONDS)
                    continue

                await self.check_fills()

                bid_price, ask_price, _ = compute_quotes(
                    mid, ticker["bid"], ticker["ask"], position_usd, self.rm.max_pos_usd
                )
                order_value = max(self.min_order_usd, self.rm.max_pos_usd * ORDER_FRACTION)
                amt = self.exchange.amount_to_precision(self.symbol, order_value / mid)
                bid_fmt = self.exchange.price_to_precision(self.symbol, bid_price)
                ask_fmt = self.exchange.price_to_precision(self.symbol, ask_price)

                await self.exchange.cancel_all_orders(self.symbol)
                await asyncio.sleep(0.5)

                if position_usd < self.rm.max_pos_usd * BUY_LIMIT_FRACTION:
                    try:
                        await self.exchange.create_limit_buy_order(self.symbol, amt, bid_fmt, params)
                        logger.info(f"BID: {amt} @ ${bid_fmt}")
                    except Exception as e:
                        logger.debug(f"Bid skipped: {e}")

                # Offer the whole holding to get back to cash as fast as possible.
                if position_usd >= self.min_order_usd:
                    try:
                        # Raises if the holding rounds to zero at the market's precision.
                        sell_amt = self.exchange.amount_to_precision(self.symbol, float(self.inventory))
                        await self.exchange.create_limit_sell_order(self.symbol, sell_amt, ask_fmt, params)
                        logger.info(f"ASK: {sell_amt} @ ${ask_fmt}")
                    except Exception as e:
                        logger.debug(f"Ask skipped: {e}")

                logger.info(f"{self.symbol}: ${mid:.4f} | {spread_bps:.1f}bps | {mood} | Pos: ${position_usd:.0f}")
                self.last_mid = mid
                await asyncio.sleep(CYCLE_SECONDS)

            except Exception as e:
                logger.error(f"{self.symbol} error: {e}")
                await asyncio.sleep(ERROR_BACKOFF_SECONDS)

        try:
            logger.info(f"{self.symbol} stopping")
            await self.exchange.cancel_all_orders(self.symbol)
        except Exception as e:
            logger.warning(f"{self.symbol} final cancel failed: {e}")
