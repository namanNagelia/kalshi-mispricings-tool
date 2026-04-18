"""Tests for the buy-then-sell market maker strategy."""

import pytest
from unittest.mock import AsyncMock

from bot.config import BotConfig
from bot.models import Orderbook, OrderbookLevel
from bot.strategies.market_maker import MarketMakerStrategy


@pytest.fixture
def strategy(config, db):
    """Create a market maker strategy with mocked client."""
    client = AsyncMock()
    s = MarketMakerStrategy(config, client, db)
    return s


def _mock_target_markets(strategy, markets):
    strategy._get_target_markets = AsyncMock(return_value=markets)


class TestSpreadCalculation:
    def test_wide_spread(self, sample_orderbook_wide):
        assert sample_orderbook_wide.best_yes_bid == 45
        assert sample_orderbook_wide.best_yes_ask == 50
        assert sample_orderbook_wide.spread == 5

    def test_narrow_spread(self, sample_orderbook_narrow):
        assert sample_orderbook_narrow.spread == 1

    def test_no_spread(self, sample_orderbook_no_spread):
        assert sample_orderbook_no_spread.spread == 0

    def test_empty_orderbook(self):
        ob = Orderbook(ticker="EMPTY")
        assert ob.best_yes_bid is None
        assert ob.best_yes_ask is None
        assert ob.spread is None


class TestBuySignals:
    @pytest.mark.asyncio
    async def test_places_buy_on_wide_spread(self, strategy, sample_orderbook_wide, db):
        """Spread >= 4c, no position, no orders → 1 buy signal at bid+1."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)

        signals = await strategy.generate_signals()

        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == "yes"
        assert sig.action == "buy"
        assert sig.price_cents == 46  # best_bid(45) + 1
        assert sig.post_only is True

    @pytest.mark.asyncio
    async def test_skips_narrow_spread(self, strategy, sample_orderbook_narrow):
        """Spread < min_spread_cents → no signal."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES"}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_narrow)

        signals = await strategy.generate_signals()
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_empty_market_list(self, strategy):
        _mock_target_markets(strategy, [])
        signals = await strategy.generate_signals()
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_skips_when_resting_order_exists(self, strategy, sample_orderbook_wide, db):
        """Already have a resting buy → don't place another."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)

        mock_resting = [
            {"ticker": "TEST-TICKER", "side": "yes", "price_cents": 46,
             "order_id": "existing-1", "created_at": "2099-01-01 00:00:00"},
        ]
        strategy.db.get_resting_orders = AsyncMock(return_value=mock_resting)

        signals = await strategy.generate_signals()
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_skips_when_at_inventory_limit(self, strategy, sample_orderbook_wide, db):
        """YES inventory at max → don't place buy."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)
        await db.upsert_position("TEST-TICKER", yes_count=4, no_count=0)

        signals = await strategy.generate_signals()
        # Should get a sell signal (has inventory), not a buy
        buys = [s for s in signals if s.side == "yes"]
        assert len(buys) == 0


class TestSellOnFill:
    @pytest.mark.asyncio
    async def test_sells_immediately_on_fill(self, strategy, sample_orderbook_wide, db):
        """Have YES inventory → immediately place sell at the ask to capture spread."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)
        # Simulate a filled buy at 46c
        await db.upsert_position("TEST-TICKER", yes_count=1, no_count=0, avg_price_cents=46)

        signals = await strategy.generate_signals()

        sells = [s for s in signals if s.side == "no"]
        assert len(sells) == 1
        sell = sells[0]
        assert sell.action == "buy"  # buying NO = selling YES
        assert sell.post_only is True
        # sell_price = best_ask(50), no_price = 100 - 50 = 50
        assert sell.price_cents == 50
        assert "SELL" in sell.reason
        assert "profit" in sell.reason.lower()

    @pytest.mark.asyncio
    async def test_sell_at_min_profit_when_spread_narrowed(self, strategy, db):
        """Spread narrowed below 4c → sell at avg_price+1 (1c profit, exit position)."""
        narrow_ob = Orderbook(
            ticker="TEST-TICKER",
            yes_bids=[OrderbookLevel(price=45, quantity=10)],
            no_bids=[OrderbookLevel(price=53, quantity=10)],  # ask = 47, spread = 2c
        )
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 47}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=narrow_ob)
        await db.upsert_position("TEST-TICKER", yes_count=1, no_count=0, avg_price_cents=46)

        signals = await strategy.generate_signals()

        sells = [s for s in signals if s.side == "no"]
        assert len(sells) == 1  # sell at avg+1 to exit
        sell = sells[0]
        # sell_price = 46 + 1 = 47, so no_price = 100 - 47 = 53
        assert sell.price_cents == 53
        assert "profit=1" in sell.reason

    @pytest.mark.asyncio
    async def test_no_sell_if_already_resting(self, strategy, sample_orderbook_wide, db):
        """Already have a sell order resting → don't place another."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)
        await db.upsert_position("TEST-TICKER", yes_count=1, no_count=0, avg_price_cents=46)

        mock_resting = [
            {"ticker": "TEST-TICKER", "side": "no", "price_cents": 51,
             "order_id": "sell-1", "created_at": "2099-01-01 00:00:00"},
        ]
        strategy.db.get_resting_orders = AsyncMock(return_value=mock_resting)

        signals = await strategy.generate_signals()

        sells = [s for s in signals if s.side == "no"]
        assert len(sells) == 0


class TestBuyTimeout:
    @pytest.mark.asyncio
    async def test_cancels_stale_buy(self, strategy, sample_orderbook_wide, db):
        """Buy order older than buy_timeout_sec → cancel."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)
        strategy.order_manager = AsyncMock()
        strategy.order_manager.cancel_all_orders = AsyncMock()

        # Resting buy from 5 minutes ago (well past 2 min timeout)
        mock_resting = [
            {"ticker": "TEST-TICKER", "side": "yes", "price_cents": 46,
             "order_id": "old-buy", "created_at": "2020-01-01 00:00:00"},
        ]
        strategy.db.get_resting_orders = AsyncMock(return_value=mock_resting)

        await strategy.generate_signals()

        strategy.order_manager.cancel_all_orders.assert_called()

    @pytest.mark.asyncio
    async def test_keeps_fresh_buy(self, strategy, sample_orderbook_wide, db):
        """Buy order within timeout → keep it, don't place new one."""
        _mock_target_markets(strategy, [
            {"ticker": "TEST-TICKER", "event_ticker": "EVENT-1", "series_ticker": "TEST-SERIES",
             "yes_bid": 45, "yes_ask": 50}
        ])
        strategy.client.get_market_orderbook = AsyncMock(return_value=sample_orderbook_wide)
        strategy.order_manager = AsyncMock()
        strategy.order_manager.cancel_all_orders = AsyncMock()

        # Resting buy from the future (always fresh)
        mock_resting = [
            {"ticker": "TEST-TICKER", "side": "yes", "price_cents": 46,
             "order_id": "fresh-buy", "created_at": "2099-01-01 00:00:00"},
        ]
        strategy.db.get_resting_orders = AsyncMock(return_value=mock_resting)

        signals = await strategy.generate_signals()

        # Should not cancel
        strategy.order_manager.cancel_all_orders.assert_not_called()
        # Should not place new buy (ticker already has resting order)
        buys = [s for s in signals if s.side == "yes"]
        assert len(buys) == 0
