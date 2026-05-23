"""Risk limits, checked against the live Kalshi portfolio before any order is sent."""

import logging
from typing import Optional

from bot.config import BotConfig
from bot.models import Portfolio, StrategySignal
from bot.utils import format_cents

logger = logging.getLogger("kalshi_bot")


class RiskManager:
    def __init__(self, config: BotConfig):
        self._limits = config.risk
        self.paused_because = ""  # empty while trading is allowed
        # What was already at risk when the bot started. The exposure limit
        # only covers what the bot adds on top of that.
        self.exposure_at_start_cents = 0

    @property
    def paused(self) -> bool:
        return bool(self.paused_because)

    def pause(self, reason: str):
        self.paused_because = reason
        logger.critical("Trading paused: %s", reason)

    def resume(self):
        self.paused_because = ""
        logger.warning("Trading resumed")

    def check(self, signals: list[StrategySignal], portfolio: Portfolio) -> Optional[str]:
        """Why these orders may not be placed together, or None if they may."""
        if self.paused:
            return f"Trading is paused: {self.paused_because}"

        new_cost = 0
        for signal in signals:
            if not 1 <= signal.price_cents <= 99 or signal.count < 1:
                return f"Bad order for {signal.ticker}: {signal.count} at {signal.price_cents}c"

            held = portfolio.position(signal.ticker)
            if held and held.side != signal.side:
                continue  # buying the other side closes the position, which lowers risk

            contracts = (
                (held.count if held else 0)
                + sum(order.remaining for order in portfolio.orders_for(signal.ticker))
                + signal.count
            )
            if contracts > self._limits.max_contracts_per_ticker:
                return (
                    f"{signal.ticker} would reach {contracts} contracts; "
                    f"the limit is {self._limits.max_contracts_per_ticker} per market"
                )
            new_cost += signal.cost_cents

        exposure = self.added_exposure_cents(portfolio) + new_cost
        if exposure > self._limits.max_total_exposure_cents:
            return (
                f"Money put at risk this session would reach {format_cents(exposure)}; "
                f"the limit is {format_cents(self._limits.max_total_exposure_cents)}"
            )
        if portfolio.balance_cents - new_cost < self._limits.min_balance_cents:
            return (
                f"This costs {format_cents(new_cost)} and would leave less than the "
                f"{format_cents(self._limits.min_balance_cents)} cash floor"
            )
        return None

    def added_exposure_cents(self, portfolio: Portfolio) -> int:
        return max(0, portfolio.exposure_cents - self.exposure_at_start_cents)

    def check_loss(self, start_equity_cents: int, portfolio: Portfolio):
        """Pause trading once this session's realized loss passes the daily limit."""
        loss = start_equity_cents - portfolio.equity_cents
        if not self.paused and loss > self._limits.max_daily_loss_cents:
            self.pause(
                f"down {format_cents(loss)} this session, past the "
                f"{format_cents(self._limits.max_daily_loss_cents)} loss limit"
            )
