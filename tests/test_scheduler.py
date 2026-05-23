"""The approve-then-trade flow."""

from datetime import datetime, timedelta, timezone

import pytest

from bot.models import Opportunity, Position, RestingOrder, StrategySignal
from bot.scheduler import Scheduler
from tests.conftest import book, market, portfolio


@pytest.fixture
def bot(config, client):
    config.mode = "live"
    config.api.api_key_id = "key"
    config.strategies.market_maker.min_spread_cents = 4
    client.get_portfolio.return_value = portfolio()
    client.get_market_orderbook.return_value = book(bid=45, ask=50)
    client.market.return_value = market(bid=45, ask=50)
    client.create_order.return_value = {"order_id": "o1", "filled": 0, "remaining": 1}
    return Scheduler(config, client)


def spread_opportunity():
    return Opportunity(
        id="market_maker:T", strategy="market_maker", kind="spread", title="T", url="", edge_cents=4,
        legs=[StrategySignal(strategy="market_maker", ticker="T", side="yes", price_cents=46)],
    )


@pytest.mark.asyncio
async def test_nothing_is_sent_until_approved(bot):
    bot.opportunities = {"market_maker:T": spread_opportunity()}
    bot.client.create_order.assert_not_called()

    await bot.trade("market_maker:T")

    bot.client.create_order.assert_called_once()
    assert bot.client.create_order.call_args.kwargs["price_cents"] == 46
    assert "market_maker:T" not in bot.opportunities


@pytest.mark.asyncio
async def test_dry_run_sends_nothing(bot):
    bot.live = False
    bot.opportunities = {"market_maker:T": spread_opportunity()}

    message = await bot.trade("market_maker:T")

    bot.client.create_order.assert_not_called()
    assert "Dry run" in message


@pytest.mark.asyncio
async def test_not_placed_when_prices_moved(bot):
    bot.opportunities = {"market_maker:T": spread_opportunity()}
    bot.client.get_market_orderbook.return_value = book(bid=49, ask=50)

    assert "prices moved" in await bot.trade("market_maker:T")
    bot.client.create_order.assert_not_called()


@pytest.mark.asyncio
async def test_not_placed_when_risk_refuses(bot):
    bot.opportunities = {"market_maker:T": spread_opportunity()}
    bot.risk.pause("testing")

    assert "paused" in await bot.trade("market_maker:T")
    bot.client.create_order.assert_not_called()


@pytest.mark.asyncio
async def test_skipped_opportunity_does_not_come_back(bot):
    bot.opportunities = {"market_maker:T": spread_opportunity()}
    bot.skip("market_maker:T")
    assert bot.opportunities == {} and "market_maker:T" in bot._skipped


@pytest.mark.asyncio
async def test_ladder_stops_at_the_first_leg_that_does_not_fill(bot):
    legs = [StrategySignal(strategy="ladder_arb", ticker=t, side="yes", price_cents=30, post_only=False)
            for t in "ABC"]
    ladder = Opportunity(id="ladder_arb:E:ladder_buy", strategy="ladder_arb", kind="ladder_buy",
                         title="E", url="", edge_cents=5, legs=legs)
    bot.opportunities = {ladder.id: ladder}
    ladder_strategy = next(s for s in bot.strategies if s.name == "ladder_arb")

    async def unchanged(opportunity):
        return opportunity
    ladder_strategy.refresh = unchanged
    bot.client.create_order.side_effect = [
        {"order_id": "1", "filled": 1, "remaining": 0},
        {"order_id": "2", "filled": 0, "remaining": 0},  # nothing to trade against
    ]

    message = await bot.trade(ladder.id)

    assert bot.client.create_order.call_count == 2  # leg C is never sent
    assert "Only 1 of 3 legs" in message


@pytest.mark.asyncio
async def test_exit_is_quoted_once_the_bid_fills(bot):
    bot._managed["T"] = 0.0
    bot.portfolio = portfolio(positions=[Position(ticker="T", side="yes", count=1, cost_cents=46)])

    await bot._manage_market_maker()

    order = bot.client.create_order.call_args.kwargs
    assert (order["side"], order["price_cents"], order["post_only"]) == ("no", 50, True)


@pytest.mark.asyncio
async def test_stale_bid_is_cancelled(bot):
    bot._managed["T"] = 0.0
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    bot.portfolio = portfolio(orders=[
        RestingOrder(order_id="o1", ticker="T", side="yes", price_cents=46, remaining=1, created_at=old)])

    await bot._manage_market_maker()

    bot.client.cancel_order.assert_called_once_with("o1", "T")


@pytest.mark.asyncio
async def test_pause_cancels_every_resting_order(bot):
    now = datetime.now(timezone.utc)
    bot.portfolio = portfolio(orders=[
        RestingOrder(order_id=i, ticker=t, side="yes", price_cents=40, remaining=1, created_at=now)
        for i, t in [("o1", "A"), ("o2", "B")]])

    await bot.pause()

    assert bot.client.cancel_order.call_count == 2
    assert bot.risk.paused


def test_positions_show_profit_at_the_price_they_could_be_sold_for(bot):
    bot.portfolio = portfolio(positions=[
        Position(ticker="T", side="yes", count=10, cost_cents=300),   # bought at 30c
        Position(ticker="U", side="no", count=10, cost_cents=300),
    ])
    bot.client.market.return_value = market(bid=45, ask=50)

    state = bot.state()

    yes, no = state["positions"]
    assert (yes["price_cents"], yes["profit_cents"]) == (45, 150)   # sell YES into the 45c bid
    assert (no["price_cents"], no["profit_cents"]) == (50, 200)     # sell NO at 100 - 50c ask
    assert state["open_profit_cents"] == 350
