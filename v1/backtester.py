"""
Trade-replay backtester for the v1 MarketMakerBot.

Replays a Kraken time-and-sales CSV (unixtime, price, volume; no header), infers each
trade's side with the tick rule, and fills the bot's resting orders when the traded
price crosses them. The maker fee is applied per fill (a negative fee is a rebate).

Put the CSV for a pair (e.g. MANAUSD.csv) in data/kraken_trades/, or set
KRAKEN_TRADES_DIR to the folder that holds it.

Run from the repository root:
    python -m v1.backtester
"""
import os
from pathlib import Path

import numpy as np
import pandas as pd

from v1.bot import MarketMakerBot

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KRAKEN_DATA_DIR = Path(os.getenv("KRAKEN_TRADES_DIR", PROJECT_ROOT / "data" / "kraken_trades"))
MAX_TRADES = 50_000


def infer_trade_sides(prices):
    """
    Tick rule: an up-tick is a buy (1), a down-tick a sell (-1), an unchanged price
    repeats the previous side. The first trade defaults to a buy.
    """
    price_diff = prices.diff()
    side = pd.Series(np.nan, index=prices.index)
    side[price_diff > 0] = 1
    side[price_diff < 0] = -1
    return side.ffill().fillna(1)


class Backtester:
    def __init__(self, pair, bot_params, maker_fee, data_dir=KRAKEN_DATA_DIR):
        self.pair = pair
        self.bot_params = bot_params
        self.maker_fee = maker_fee
        self.data_dir = Path(data_dir)
        self.data_path = next(self.data_dir.glob(f"{pair.replace('/', '')}*.csv"), None)
        self.column_names = ["unixtime", "price", "volume"]
        self.trade_history = None

    def load_data(self):
        """Load the trade file and add datetime and inferred side columns."""
        if not self.data_path or not self.data_path.exists():
            print(f"Error: no data file for {self.pair} in {self.data_dir}.")
            return False

        print(f"Loading data from {self.data_path}...")
        trades = pd.read_csv(self.data_path, header=None, names=self.column_names)
        trades["price"] = pd.to_numeric(trades["price"])
        trades["volume"] = pd.to_numeric(trades["volume"])
        trades["datetime"] = pd.to_datetime(trades["unixtime"], unit="s")
        trades["inferred_side"] = infer_trade_sides(trades["price"])

        self.trade_history = trades.tail(MAX_TRADES).reset_index(drop=True)
        print(f"Loaded {len(self.trade_history)} trades.")
        return True

    def run(self):
        if not self.load_data():
            return None

        bot = MarketMakerBot(pair=self.pair, **self.bot_params)
        initial_balance = bot.initial_portfolio_value
        trade_count = 0

        print(f"\n--- Backtest for {self.pair} ---")
        print(f"Initial balance: ${initial_balance:.2f}")

        last_bid, last_ask = 0, 0
        for trade in self.trade_history.itertuples(index=False):
            market_price = trade.price
            side = trade.inferred_side

            bot.update_market_state(side=side, volume=trade.volume)

            # Rebuild an approximate top of book: a buy prints at the ask, a sell at the bid.
            if side == 1:
                simulated_ask = market_price
                simulated_bid = last_bid if last_bid != 0 else market_price * 0.9999
            else:
                simulated_bid = market_price
                simulated_ask = last_ask if last_ask != 0 else market_price * 1.0001
            last_bid, last_ask = simulated_bid, simulated_ask

            filled = None
            if bot.active_buy_order and market_price <= bot.active_buy_order["price"]:
                filled = ("buy", bot.active_buy_order)
            elif bot.active_sell_order and market_price >= bot.active_sell_order["price"]:
                filled = ("sell", bot.active_sell_order)

            if filled:
                fill_side, order = filled
                bot.on_fill(order_id=order["id"], side=fill_side, price=order["price"], size=order["size"])
                bot.quote_balance -= order["price"] * order["size"] * self.maker_fee
                trade_count += 1

            bot.reconcile_orders(best_bid=simulated_bid, best_ask=simulated_ask)

        final_price = self.trade_history.iloc[-1]["price"]
        inventory_value = bot.inventory * final_price
        final_balance = bot.quote_balance + inventory_value
        pnl = final_balance - initial_balance

        print("\n--- Backtest complete ---")
        print(f"Period: {self.trade_history.iloc[0]['datetime']} to {self.trade_history.iloc[-1]['datetime']}")
        print(f"Fills: {trade_count}")
        print(f"Final balance: ${final_balance:.2f} (from ${initial_balance:.2f})")
        print(f"PnL: ${pnl:.2f} ({pnl / initial_balance * 100:.2f}%)")
        print(f"  Quote balance: ${bot.quote_balance:.2f}")
        print(f"  Inventory: {bot.inventory:.4f} {self.pair.split('/')[0]} (value ${inventory_value:.2f})")
        return {"fills": trade_count, "final_balance": final_balance, "pnl": pnl}


if __name__ == "__main__":
    # Experiment: inventory and trade-flow skew, assuming a 0.02% maker rebate.
    params = {
        "max_inventory": 500.0,
        "base_spread": 0.0030,
        "skew_intensity": 0.1,
        "trade_flow_intensity": 0.2,
        "order_size_quote": 25.0,
        "relist_threshold": 0.0005,
        "min_order_value": 5.0,
    }
    Backtester(pair="MANA/USD", bot_params=params, maker_fee=-0.0002).run()
