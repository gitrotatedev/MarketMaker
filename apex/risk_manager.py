"""
Shared risk manager for the Apex workers: drawdown kill-switch, per-coin position cap,
currency conversion and fee/P&L bookkeeping. One instance is shared by every worker.
"""
import logging

logger = logging.getLogger("RiskManager")

# Static FX table (USD per unit), used to value quote balances. Update periodically.
DEFAULT_FX_RATES = {
    "USD": 1.0,
    "USDT": 1.0,
    "USDC": 1.0,
    "CAD": 0.71,
    "EUR": 1.08,
    "GBP": 1.26,
}


def normalise_currency(code: str) -> str:
    """
    Strip Kraken's legacy asset prefix: ZUSD -> USD, ZEUR -> EUR, XXBT -> XBT.
    Only four-letter codes starting with X or Z are touched, so USDT or XTZ stay as they are.
    """
    code = code.upper()
    if len(code) == 4 and code[0] in "XZ" and code not in DEFAULT_FX_RATES:
        return code[1:]
    return code


class RiskManager:
    def __init__(self, max_total_capital=100, max_pos_usd=25, max_drawdown_pct=0.0648,
                 fx_rates=None):
        """
        Args:
            max_total_capital: capital the bot may use, in USD. The drawdown baseline is
                capped at this value even if the account holds more.
            max_pos_usd: maximum position per coin, in USD.
            max_drawdown_pct: loss from the baseline that trips the kill-switch.
        """
        self.max_total_capital = max_total_capital
        self.max_pos_usd = max_pos_usd
        self.max_drawdown_pct = max_drawdown_pct
        self.fx_rates = dict(fx_rates or DEFAULT_FX_RATES)

        self.start_balance_usd = None
        self.is_emergency_stop = False

        self.fees_paid_usd = 0.0
        self.rebates_earned_usd = 0.0
        self.total_trades = 0
        self.winning_trades = 0
        self.losing_trades = 0

        logger.info("Risk Manager initialised")
        logger.info(f"   Max capital: ${max_total_capital}")
        logger.info(f"   Max position: ${max_pos_usd} per coin")
        logger.info(f"   Stop loss: {self.max_drawdown_pct:.2%}")

    def get_usd_value(self, amount: float, currency: str) -> float:
        """Convert an amount to USD with the static FX table (unknown currencies count at 1.0)."""
        return amount * self.fx_rates.get(normalise_currency(currency), 1.0)

    def check_safety(self, current_equity_usd: float) -> bool:
        """
        Return False (and latch the emergency stop) once equity has fallen
        max_drawdown_pct below the baseline. The first call sets the baseline to the
        lower of the equity seen and max_total_capital.
        """
        if self.is_emergency_stop:
            return False

        if self.start_balance_usd is None:
            self.start_balance_usd = min(current_equity_usd, self.max_total_capital)
            logger.info(f"[RISK] Virtual baseline set at ${self.start_balance_usd:.2f}")
            return True

        loss_usd = self.start_balance_usd - current_equity_usd
        drawdown_pct = loss_usd / self.start_balance_usd if self.start_balance_usd > 0 else 0

        if drawdown_pct > 0.01:
            logger.warning(f"Drawdown: ${loss_usd:.2f} ({drawdown_pct:.2%})")

        if drawdown_pct >= self.max_drawdown_pct:
            logger.critical("KILL-SWITCH ACTIVATED")
            logger.critical(f"   Start: ${self.start_balance_usd:.2f}")
            logger.critical(f"   Current: ${current_equity_usd:.2f}")
            logger.critical(f"   Loss: ${loss_usd:.2f} ({drawdown_pct:.2%})")
            self.is_emergency_stop = True
            return False

        return True

    def record_trade(self, side: str, amount_usd: float, fee_usd: float,
                     price: float, pnl_usd: float = 0, is_maker: bool = True):
        """
        Record a fill. A negative fee on a maker fill counts as a rebate; a positive fee
        counts as paid. Sells with non-zero realised P&L count as wins or losses.
        """
        self.total_trades += 1

        if is_maker and fee_usd < 0:
            self.rebates_earned_usd += abs(fee_usd)
            logger.info(f"Rebate earned: ${abs(fee_usd):.4f}")
        elif fee_usd > 0:
            self.fees_paid_usd += fee_usd
            logger.info(f"Fee paid: ${fee_usd:.4f}")

        if side == "sell" and pnl_usd != 0:
            if pnl_usd > 0:
                self.winning_trades += 1
                logger.info(f"Win: ${pnl_usd:.2f}")
            else:
                self.losing_trades += 1
                logger.warning(f"Loss: ${pnl_usd:.2f}")

        report = self.get_status_report()
        logger.info(f"Stats: {self.total_trades} trades | Net fees: ${report['net_fees']:.2f} | "
                    f"Win rate: {report['win_rate_pct']:.1f}%")

    def get_status_report(self) -> dict:
        closed = self.winning_trades + self.losing_trades
        return {
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "win_rate_pct": self.winning_trades / closed * 100 if closed else 0.0,
            "fees_paid": self.fees_paid_usd,
            "rebates_earned": self.rebates_earned_usd,
            "net_fees": self.rebates_earned_usd - self.fees_paid_usd,
            "emergency_stop": self.is_emergency_stop,
        }
