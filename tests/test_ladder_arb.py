"""Ladder arbitrage: the maths, and which events count as a ladder."""

import pytest

from bot.strategies.ladder_arb import LadderArbStrategy
from tests.conftest import book, market


@pytest.fixture
def strategy(config, client):
    config.strategies.ladder_arb.min_edge_cents = 2
    return LadderArbStrategy(config, client)


def ladder(asks=None, bids=None, size=10):
    """Brackets A, B, C... as (market, orderbook) pairs."""
    n = len(asks or bids)
    asks, bids = asks or [None] * n, bids or [None] * n
    return [(market(ticker=t, bid=b or 0, ask=a or 0), book(t, bid=b, ask=a, size=size))
            for t, a, b in zip("ABCDEF", asks, bids)]


def opportunity(strategy, kind, brackets):
    legs = strategy.buy_legs(brackets) if kind == "ladder_buy" else strategy.sell_legs(brackets)
    return strategy._opportunity("EVENT", kind, legs)


class TestBuyTheSet:
    def test_set_under_a_dollar_is_an_arbitrage(self, strategy):
        found = opportunity(strategy, "ladder_buy", ladder(asks=[22, 32, 38]))
        # 92c buys $1. Fees are 2c a leg, so 2c is left.
        assert found.numbers == {"cost": 92, "fees": 6, "payout": 100}
        assert found.edge_cents == 2
        assert [(leg.side, leg.price_cents, leg.post_only) for leg in found.legs] == [
            ("yes", 22, False), ("yes", 32, False), ("yes", 38, False)]

    def test_fees_can_eat_the_edge(self, strategy):
        assert opportunity(strategy, "ladder_buy", ladder(asks=[33, 32, 33])) is None

    def test_set_at_a_dollar_is_not(self, strategy):
        assert opportunity(strategy, "ladder_buy", ladder(asks=[33, 34, 33])) is None

    def test_a_bracket_with_no_offer_rules_it_out(self, strategy):
        assert strategy.buy_legs(ladder(asks=[22, 32, None])) == []

    def test_a_bracket_with_too_little_on_offer_rules_it_out(self, strategy):
        assert strategy.buy_legs(ladder(asks=[22, 32, 38], size=0)) == []


class TestSellTheSet:
    def test_bids_over_a_dollar_are_an_arbitrage(self, strategy):
        found = opportunity(strategy, "ladder_sell", ladder(bids=[40, 40, 30]))
        # NO costs 60 + 60 + 70 = 190c and at least two of the three pay $1.
        assert found.numbers == {"cost": 190, "fees": 6, "payout": 200}
        assert found.edge_cents == 4
        assert [(leg.side, leg.price_cents) for leg in found.legs] == [("no", 60), ("no", 60), ("no", 70)]

    def test_brackets_without_a_bid_are_left_out(self, strategy):
        found = opportunity(strategy, "ladder_sell", ladder(bids=[45, 35, 30, None]))
        assert len(found.legs) == 3

    def test_bids_under_a_dollar_are_not(self, strategy):
        assert opportunity(strategy, "ladder_sell", ladder(bids=[30, 33, 33])) is None


class TestWhichEventsAreLadders:
    def brackets(self, **change_last):
        return [market("A"), market("B"), market("C", **change_last)]

    def test_complete_tradable_event_is_a_ladder(self, strategy):
        assert list(strategy._group_ladders(self.brackets())) == ["E"]

    @pytest.mark.parametrize("flaw", [
        {"status": "closed"},            # a bracket that cannot be bought
        {"_mutually_exclusive": False},  # more than one bracket could win
        {"_whole_cents": False},
        {"days": 0},                     # closing too soon
    ])
    def test_one_bad_bracket_drops_the_whole_event(self, strategy, flaw):
        assert strategy._group_ladders(self.brackets(**flaw)) == {}

    def test_single_market_event_is_not_a_ladder(self, strategy):
        assert strategy._group_ladders([market("A")]) == {}


@pytest.mark.asyncio
async def test_scan_finds_the_mispriced_ladder(strategy):
    markets = [market("A", ask=22), market("B", ask=32), market("C", ask=38)]
    books = {"A": book("A", ask=22), "B": book("B", ask=32), "C": book("C", ask=38)}
    strategy.client.get_all_markets_via_events.return_value = markets
    strategy.client.get_market_orderbook.side_effect = lambda ticker: books[ticker]

    found = await strategy.scan()

    assert [o.id for o in found] == ["ladder_arb:E:ladder_buy"]
    assert await strategy.refresh(found[0]) is not None

    books["C"] = book("C", ask=48)  # the price moves before approval
    assert await strategy.refresh(found[0]) is None


@pytest.mark.asyncio
async def test_scan_skips_an_event_when_an_orderbook_fails(strategy):
    markets = [market("A", ask=22), market("B", ask=32), market("C", ask=38)]
    strategy.client.get_all_markets_via_events.return_value = markets
    strategy.client.get_market_orderbook.side_effect = RuntimeError("timeout")

    assert await strategy.scan() == []
