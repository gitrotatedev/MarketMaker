"""
Simple market-making strategy used by the v1 backtester.

The bot keeps one bid and one ask around a skewed mid price:
- inventory skew lowers both quotes when it is long, to encourage selling;
- trade-flow skew raises them when recent market trades are mostly buys.

It does not talk to an exchange. `reconcile_orders` returns a list of PLACE/CANCEL
actions and the caller (the backtester) decides what fills.
"""
import time
from collections import deque


class MarketMakerBot:
    def __init__(self, pair, max_inventory, base_spread, skew_intensity,
                 order_size_quote, relist_threshold, trade_flow_intensity,
                 min_order_value=5.0, initial_quote_balance=1000.0):
        self.pair = pair
        self.max_inventory = float(max_inventory)          # in base units
        self.base_spread = float(base_spread)              # e.g. 0.003 = 0.30%
        self.skew_intensity = float(skew_intensity)
        self.order_size_quote = float(order_size_quote)
        self.relist_threshold = float(relist_threshold)    # re-quote when price drifts this far
        self.min_order_value = float(min_order_value)
        self.trade_flow_intensity = float(trade_flow_intensity)

        self.initial_portfolio_value = float(initial_quote_balance)
        self.quote_balance = self.initial_portfolio_value
        self.inventory = 0.0

        self.active_buy_order = None
        self.active_sell_order = None

        # Signed volume of the last 20 market trades (+ buy, - sell).
        self.recent_trades = deque(maxlen=20)

    def update_market_state(self, side, volume):
        """Record a market trade; side is 1 for a buy and anything else for a sell."""
        self.recent_trades.append(volume if side == 1 else -volume)

    def calculate_quotes(self, best_bid, best_ask):
        """Return (bid, ask) around the skewed mid price, or (None, None) if the book is invalid."""
        if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
            return None, None

        mid_price = (best_bid + best_ask) / 2

        # Inventory skew: being long pushes quotes down.
        inventory_ratio = self.inventory / self.max_inventory if self.max_inventory > 0 else 0
        inventory_skew = mid_price * self.skew_intensity * inventory_ratio

        # Trade-flow skew: net buying pushes quotes up. Normalised by the volume our own
        # order size would represent over the same number of trades.
        flow_imbalance = sum(self.recent_trades) if self.recent_trades else 0
        max_possible_volume = (self.order_size_quote / mid_price) * len(self.recent_trades)
        normalized_flow = flow_imbalance / max_possible_volume if max_possible_volume > 0 else 0
        trade_flow_skew = mid_price * self.trade_flow_intensity * normalized_flow

        skewed_mid = mid_price - inventory_skew + trade_flow_skew
        ideal_bid = skewed_mid * (1 - self.base_spread / 2)
        ideal_ask = skewed_mid * (1 + self.base_spread / 2)

        if ideal_bid >= ideal_ask:
            return None, None
        return ideal_bid, ideal_ask

    def reconcile_orders(self, best_bid, best_ask):
        """Compare ideal quotes with the active orders and return the actions needed."""
        actions = []
        ideal_bid, ideal_ask = self.calculate_quotes(best_bid, best_ask)

        if ideal_bid is None or ideal_ask is None:
            for attr in ("active_buy_order", "active_sell_order"):
                order = getattr(self, attr)
                if order:
                    actions.append({"action": "CANCEL", "order_id": order["id"]})
                    setattr(self, attr, None)
            return actions

        if self.active_buy_order:
            drift = abs(self.active_buy_order["price"] - ideal_bid) / ideal_bid
            if drift > self.relist_threshold:
                actions.append({"action": "CANCEL", "order_id": self.active_buy_order["id"]})
                self.active_buy_order = None

        if (not self.active_buy_order and self.inventory < self.max_inventory
                and self.quote_balance >= self.order_size_quote):
            buy_size = self.order_size_quote / ideal_bid
            actions.append({"action": "PLACE", "side": "buy", "price": ideal_bid, "size": buy_size})
            self.active_buy_order = {"id": f"buy_{time.time()}", "price": ideal_bid, "size": buy_size}

        if self.active_sell_order:
            drift = abs(self.active_sell_order["price"] - ideal_ask) / ideal_ask
            if drift > self.relist_threshold:
                actions.append({"action": "CANCEL", "order_id": self.active_sell_order["id"]})
                self.active_sell_order = None

        if not self.active_sell_order and self.inventory > 0:
            sell_size = min(self.inventory, self.order_size_quote / ideal_ask)
            if sell_size * ideal_ask >= self.min_order_value:
                actions.append({"action": "PLACE", "side": "sell", "price": ideal_ask, "size": sell_size})
                self.active_sell_order = {"id": f"sell_{time.time()}", "price": ideal_ask, "size": sell_size}

        return actions

    def on_fill(self, order_id, side, price, size):
        """Update cash and inventory after a fill."""
        if side == "buy":
            if self.active_buy_order and self.active_buy_order["id"] == order_id:
                self.active_buy_order = None
            self.inventory += size
            self.quote_balance -= size * price
        elif side == "sell":
            if self.active_sell_order and self.active_sell_order["id"] == order_id:
                self.active_sell_order = None
            self.inventory -= size
            self.quote_balance += size * price
