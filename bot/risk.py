"""Risk manager: kill switch, position/loss limits, signal validation."""

import logging
from typing import Optional

from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal

logger = logging.getLogger("kalshi_bot")


class RiskManager:
    """Validates trading signals against risk constraints."""

    def __init__(self, config: BotConfig, db: Database):
        self.config = config
        self.db = db
        self._risk_cfg = config.risk

    async def validate_signal(self, signal: StrategySignal, balance_cents: int) -> tuple[bool, str]:
        """Validate a trading signal against all risk checks.

        Returns (is_valid, rejection_reason).
        """
        # 1. Kill switch
        if await self.db.is_kill_switch_active():
            return False, "Kill switch is active"

        # Detect closing/netting trades: buying opposite side of existing position
        position = await self.db.get_position(signal.ticker)
        is_closing = False
        if position:
            if signal.side == "no" and position["yes_count"] > 0:
                is_closing = True  # buying NO to close YES
            elif signal.side == "yes" and position["no_count"] > 0:
                is_closing = True  # buying YES to close NO

        # 2. Position limit per ticker — skip for closing trades
        if position and not is_closing:
            current_count = position["yes_count"] + position["no_count"]
            if current_count + signal.count > self._risk_cfg.max_contracts_per_ticker:
                reason = f"Position limit: {current_count}+{signal.count} > {self._risk_cfg.max_contracts_per_ticker} for {signal.ticker}"
                await self._log_risk_event("position_limit", reason)
                return False, reason

        # 3. Total exposure — skip for closing trades (they reduce net exposure)
        if not is_closing:
            total_exposure = await self.db.get_total_exposure_cents()
            order_cost = signal.price_cents * signal.count
            if total_exposure + order_cost > self._risk_cfg.max_total_exposure_cents:
                reason = f"Exposure limit: {total_exposure}+{order_cost} > {self._risk_cfg.max_total_exposure_cents}"
                await self._log_risk_event("exposure_limit", reason)
                return False, reason

        # 4. Daily loss limit
        daily_pnl = await self.db.get_daily_pnl()
        if daily_pnl < -self._risk_cfg.max_daily_loss_cents:
            reason = f"Daily loss limit: PnL={daily_pnl}c exceeds -{self._risk_cfg.max_daily_loss_cents}c"
            await self.activate_kill_switch(reason)
            return False, reason

        # 5. Minimum balance
        order_cost = signal.price_cents * signal.count
        if balance_cents - order_cost < self._risk_cfg.min_balance_cents:
            reason = f"Balance limit: {balance_cents}-{order_cost} < {self._risk_cfg.min_balance_cents}c min"
            await self._log_risk_event("balance_limit", reason)
            return False, reason

        # 6. Basic sanity: price in valid range
        if not (1 <= signal.price_cents <= 99):
            return False, f"Invalid price: {signal.price_cents}c (must be 1-99)"

        if signal.count < 1:
            return False, f"Invalid count: {signal.count}"

        return True, ""

    async def activate_kill_switch(self, reason: str):
        """Activate the kill switch and log the event."""
        await self.db.set_kill_switch(True)
        await self._log_risk_event("kill_switch", reason)
        logger.critical("KILL SWITCH ACTIVATED: %s", reason)

    async def deactivate_kill_switch(self):
        """Deactivate the kill switch."""
        await self.db.set_kill_switch(False)
        logger.warning("Kill switch deactivated")

    async def is_kill_switch_active(self) -> bool:
        return await self.db.is_kill_switch_active()

    async def _log_risk_event(self, event_type: str, reason: str, details: str = ""):
        await self.db.insert_risk_event(event_type, reason, details)
        logger.warning("Risk event [%s]: %s", event_type, reason)
