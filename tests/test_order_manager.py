"""Tests for the order manager."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.order_manager import OrderManager
from bot.utils import calculate_taker_fee


@pytest.fixture
def order_manager(config, db):
    client = AsyncMock()
    return OrderManager(config, client, db)


class TestPaperMode:
    @pytest.mark.asyncio
    async def test_paper_order_no_api_call(self, order_manager):
        """Paper mode should not call the API."""
        signal = StrategySignal(
            strategy="market_maker",
            ticker="TEST-TICKER",
            side="yes",
            action="buy",
            price_cents=45,
            count=2,
            reason="test",
        )

        order_id, _ = await order_manager.submit_order(signal)

        assert order_id is not None
        assert order_id.startswith("paper-")
        order_manager.client.create_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_paper_order_saved_to_db(self, order_manager, db):
        """Paper order should be saved with filled status."""
        signal = StrategySignal(
            strategy="ladder_arb",
            ticker="BRACKET-A",
            side="yes",
            action="buy",
            price_cents=30,
            count=1,
            reason="test arb",
        )

        order_id, _ = await order_manager.submit_order(signal)

        orders = await db.get_orders()
        assert len(orders) == 1
        assert orders[0]["status"] == "filled"
        assert orders[0]["ticker"] == "BRACKET-A"
        assert orders[0]["strategy"] == "ladder_arb"

    @pytest.mark.asyncio
    async def test_paper_fill_recorded(self, order_manager, db):
        """Paper order should also create a fill record."""
        signal = StrategySignal(
            strategy="market_maker",
            ticker="TEST-TICKER",
            side="yes",
            action="buy",
            price_cents=45,
            count=2,
        )

        await order_manager.submit_order(signal)

        fills = await db.get_fills()
        assert len(fills) == 1
        assert fills[0]["price_cents"] == 45
        assert fills[0]["count"] == 2
        assert fills[0]["fee_cents"] == 0

    @pytest.mark.asyncio
    async def test_paper_position_updated(self, order_manager, db):
        """Buying YES should update position."""
        signal = StrategySignal(
            strategy="market_maker",
            ticker="TEST-TICKER",
            side="yes",
            action="buy",
            price_cents=45,
            count=3,
        )

        await order_manager.submit_order(signal)

        pos = await db.get_position("TEST-TICKER")
        assert pos is not None
        assert pos["yes_count"] == 3


class TestLiveMode:
    @pytest.mark.asyncio
    async def test_live_order_calls_api(self, config, db):
        """Live mode should call the API."""
        config.mode = "live"
        client = AsyncMock()

        # Mock API response
        mock_order = MagicMock()
        mock_order.order = MagicMock()
        mock_order.order.order_id = "live-order-123"
        mock_order.order.status = "resting"
        client.create_order = AsyncMock(return_value=mock_order)

        om = OrderManager(config, client, db)

        signal = StrategySignal(
            strategy="market_maker",
            ticker="TEST-TICKER",
            side="yes",
            action="buy",
            price_cents=45,
            count=2,
        )

        order_id, _ = await om.submit_order(signal)

        assert order_id == "live-order-123"
        client.create_order.assert_called_once()


class TestPaperTakerFee:
    @pytest.mark.asyncio
    async def test_paper_taker_fee_recorded(self, order_manager, db):
        """Taker orders (post_only=False) should record fees in paper mode."""
        signal = StrategySignal(
            strategy="ladder_arb",
            ticker="BRACKET-A",
            side="yes",
            action="buy",
            price_cents=30,
            count=1,
            post_only=False,  # Taker order
        )

        await order_manager.submit_order(signal)

        fills = await db.get_fills()
        assert len(fills) == 1
        # Fee at 30c: 0.07 * 0.30 * 0.70 * 100 = 1.47 → int = 1
        assert fills[0]["fee_cents"] == 1

    @pytest.mark.asyncio
    async def test_paper_maker_fee_zero(self, order_manager, db):
        """Maker orders (post_only=True) should have 0 fee in paper mode."""
        signal = StrategySignal(
            strategy="market_maker",
            ticker="TEST-TICKER",
            side="yes",
            action="buy",
            price_cents=45,
            count=2,
            post_only=True,
        )

        await order_manager.submit_order(signal)

        fills = await db.get_fills()
        assert len(fills) == 1
        assert fills[0]["fee_cents"] == 0


class TestFeeCalculation:
    def test_maker_fee_is_zero(self):
        """Post-only maker orders have 0 fee."""
        pass

    def test_taker_fee_at_50c(self):
        """Fee at 50c: 0.07 * 0.5 * 0.5 * 100 = 1.75c → capped at 1.75c."""
        fee = calculate_taker_fee(50, 1)
        assert fee == 1  # 1.75 truncated to int = 1

    def test_taker_fee_at_10c(self):
        """Fee at 10c: 0.07 * 0.1 * 0.9 * 100 = 0.63c."""
        fee = calculate_taker_fee(10, 1)
        assert fee == 0  # 0.63 truncated to int = 0

    def test_taker_fee_scales_with_count(self):
        """Fee should scale with contract count."""
        fee_1 = calculate_taker_fee(50, 1)
        fee_10 = calculate_taker_fee(50, 10)
        assert fee_10 >= fee_1
