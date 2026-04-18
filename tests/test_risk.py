"""Tests for the risk manager."""

import pytest
from unittest.mock import AsyncMock

from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.risk import RiskManager


@pytest.fixture
def risk(config, db):
    return RiskManager(config, db)


def make_signal(price=45, count=2, ticker="TEST-TICKER"):
    return StrategySignal(
        strategy="test",
        ticker=ticker,
        side="yes",
        action="buy",
        price_cents=price,
        count=count,
    )


class TestKillSwitch:
    @pytest.mark.asyncio
    async def test_kill_switch_blocks_signals(self, risk, db):
        """When kill switch is active, all signals should be rejected."""
        await db.set_kill_switch(True)

        valid, reason = await risk.validate_signal(make_signal(), balance_cents=5000)
        assert valid is False
        assert "Kill switch" in reason

    @pytest.mark.asyncio
    async def test_kill_switch_deactivate(self, risk, db):
        """After deactivation, signals should pass."""
        await db.set_kill_switch(True)
        await risk.deactivate_kill_switch()

        valid, reason = await risk.validate_signal(make_signal(), balance_cents=5000)
        assert valid is True

    @pytest.mark.asyncio
    async def test_kill_switch_persists(self, risk, db):
        """Kill switch state should persist in DB."""
        await risk.activate_kill_switch("test reason")
        assert await db.is_kill_switch_active() is True

        # Verify risk event was logged
        events = await db.get_risk_events()
        assert len(events) >= 1
        assert events[0]["event_type"] == "kill_switch"


class TestPositionLimits:
    @pytest.mark.asyncio
    async def test_within_limit(self, risk, db):
        """Should pass when under position limit."""
        await db.upsert_position("TEST-TICKER", yes_count=3, no_count=0)

        valid, reason = await risk.validate_signal(make_signal(count=2), balance_cents=5000)
        assert valid is True

    @pytest.mark.asyncio
    async def test_exceeds_limit(self, risk, db):
        """Should reject when exceeding position limit (max 10)."""
        await db.upsert_position("TEST-TICKER", yes_count=9, no_count=0)

        valid, reason = await risk.validate_signal(make_signal(count=2), balance_cents=5000)
        assert valid is False
        assert "Position limit" in reason


class TestDailyLoss:
    @pytest.mark.asyncio
    async def test_daily_loss_triggers_kill_switch(self, risk, db):
        """Exceeding daily loss limit should activate kill switch."""
        # Insert a PnL snapshot showing big loss
        await db.insert_pnl_snapshot(
            balance_cents=3000,
            equity_cents=3000,
            daily_pnl_cents=-1500,  # Exceeds -$10 limit
        )

        valid, reason = await risk.validate_signal(make_signal(), balance_cents=3000)
        assert valid is False
        assert await db.is_kill_switch_active() is True


class TestBalanceLimit:
    @pytest.mark.asyncio
    async def test_balance_too_low(self, risk, db):
        """Should reject when order would drop below min balance."""
        # Order cost = 45 * 2 = 90c, balance after = 1050 - 90 = 960 < 1000 min
        valid, reason = await risk.validate_signal(make_signal(), balance_cents=1050)
        assert valid is False
        assert "Balance limit" in reason

    @pytest.mark.asyncio
    async def test_balance_sufficient(self, risk, db):
        """Should pass with sufficient balance."""
        valid, reason = await risk.validate_signal(make_signal(), balance_cents=5000)
        assert valid is True


class TestSanityChecks:
    @pytest.mark.asyncio
    async def test_invalid_price_zero(self, risk, db):
        valid, _ = await risk.validate_signal(make_signal(price=0), balance_cents=5000)
        assert valid is False

    @pytest.mark.asyncio
    async def test_invalid_price_100(self, risk, db):
        valid, _ = await risk.validate_signal(make_signal(price=100), balance_cents=5000)
        assert valid is False

    @pytest.mark.asyncio
    async def test_invalid_count(self, risk, db):
        valid, _ = await risk.validate_signal(make_signal(count=0), balance_cents=5000)
        assert valid is False
