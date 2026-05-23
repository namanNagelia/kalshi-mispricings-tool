"""Market maker: which spreads it shows and how it prices the two orders."""

import pytest

from bot.models import Position
from bot.strategies.market_maker import MarketMakerStrategy
from tests.conftest import book, market


@pytest.fixture
def strategy(config, client):
    config.strategies.market_maker.min_spread_cents = 4
    config.market_filters.min_volume = 100
    config.market_filters.series_prefixes = []
    return MarketMakerStrategy(config, client)


async def scan(strategy, markets, live_book):
    strategy.client.get_all_markets_via_events.return_value = markets
    strategy.client.get_market_orderbook.return_value = live_book
    return await strategy.scan()


@pytest.mark.asyncio
async def test_wide_spread_becomes_a_bid_one_cent_inside(strategy):
    found = await scan(strategy, [market(bid=45, ask=50)], book(bid=45, ask=50))

    assert len(found) == 1
    leg = found[0].legs[0]
    assert (leg.side, leg.price_cents, leg.post_only) == ("yes", 46, True)
    assert found[0].edge_cents == 4  # buy at 46, sell at 50
    assert found[0].numbers == {"bid": 45, "ask": 50}


@pytest.mark.asyncio
async def test_narrow_quote_is_never_fetched(strategy):
    assert await scan(strategy, [market(bid=49, ask=50)], book(bid=49, ask=50)) == []
    strategy.client.get_market_orderbook.assert_not_called()


@pytest.mark.asyncio
async def test_spread_that_closed_on_the_live_book_is_dropped(strategy):
    assert await scan(strategy, [market(bid=45, ask=50)], book(bid=49, ask=50)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unwanted", [
    {"volume": 10},            # too thin
    {"days": 30},              # closes too far out
    {"_whole_cents": False},   # priced in fractions of a cent
    {"ask": 0},                # one-sided quote
])
async def test_filters(strategy, unwanted):
    assert await scan(strategy, [market(**unwanted)], book(bid=45, ask=50)) == []


@pytest.mark.asyncio
async def test_refresh_reprices_from_the_live_book(strategy):
    found = await scan(strategy, [market(bid=45, ask=50)], book(bid=45, ask=50))
    strategy.client.market.return_value = market(bid=45, ask=50)

    strategy.client.get_market_orderbook.return_value = book(bid=40, ask=50)
    assert (await strategy.refresh(found[0])).legs[0].price_cents == 41

    strategy.client.get_market_orderbook.return_value = book(bid=48, ask=50)
    assert await strategy.refresh(found[0]) is None


def test_exit_offers_at_the_ask(strategy):
    held = Position(ticker="T", side="yes", count=1, cost_cents=46)
    quote = strategy.exit_quote(held, book(bid=45, ask=50))
    # Selling YES at 50 is sent as buying NO at 50.
    assert (quote.side, quote.price_cents, quote.count, quote.post_only) == ("no", 50, 1, True)


def test_exit_never_sells_below_cost(strategy):
    held = Position(ticker="T", side="yes", count=1, cost_cents=46)
    quote = strategy.exit_quote(held, book(bid=40, ask=44))
    assert quote.price_cents == 100 - 47  # one cent over cost
