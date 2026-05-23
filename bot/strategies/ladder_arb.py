"""Ladder arbitrage: bracket events where the prices do not add up to $1."""

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from bot.models import Opportunity, Orderbook, StrategySignal
from bot.strategies.base import BaseStrategy
from bot.utils import calculate_taker_fee, parse_time

logger = logging.getLogger("kalshi_bot")

Bracket = tuple[dict, Orderbook]  # a market and its live orderbook


class LadderArbStrategy(BaseStrategy):
    """Looks at events whose brackets are mutually exclusive, so at most one pays $1.

    Buy the set: if YES on every bracket costs under $1 in total, buying all
    of them locks in the difference, provided one bracket must win.

    Sell the set: if the YES bids add up to over $1, buying NO on each of those
    brackets locks in the difference. At most one NO can lose, so this holds
    for any subset and even if no bracket wins.

    Legs cross the spread, so each pays a taker fee.
    """

    name = "ladder_arb"
    label = "Ladders"

    def __init__(self, config, client):
        super().__init__(config, client)
        self._cfg = config.strategies.ladder_arb
        self._ladders: dict[str, list[dict]] = {}

    def update_interval(self) -> int:
        return self._cfg.scan_interval_sec

    async def scan(self) -> list[Opportunity]:
        markets = await self.client.get_all_markets_via_events(categories=set(self._cfg.categories))
        self._ladders = self._group_ladders(markets)

        found = []
        for event, brackets in self._ladders.items():
            if not self._looks_promising(brackets):
                continue
            try:
                found.extend(await self._analyze(event, brackets))
            except Exception as e:
                logger.warning("Could not analyze ladder %s: %s", event, e)

        self.last_scan = f"{len(self._ladders)} ladders checked, {len(found)} mispriced"
        self.near_misses = self._cheapest_sets(3)
        return found

    def _cheapest_sets(self, how_many: int) -> list[dict]:
        """The ladders whose full set of YES is quoted cheapest, mispriced or not."""
        priced = [
            (sum(m["yes_ask"] for m in brackets), brackets[0])
            for brackets in self._ladders.values()
            if all(m["yes_ask"] for m in brackets)
        ]
        priced.sort(key=lambda pair: pair[0])
        return [
            {"title": m["_event_title"], "url": m["_url"], "text": f"full set quoted at {cost}c"}
            for cost, m in priced[:how_many]
        ]

    async def refresh(self, opportunity: Opportunity) -> Optional[Opportunity]:
        event = opportunity.id.split(":")[1]
        if event not in self._ladders:
            return None
        current = await self._analyze(event, self._ladders[event])
        return next((o for o in current if o.id == opportunity.id), None)

    def _group_ladders(self, markets: list[dict]) -> dict[str, list[dict]]:
        """Brackets by event, keeping only events where every bracket can be traded.

        One missing bracket would make an ordinary ladder look mispriced, so
        nothing is filtered per market here: an event is all in or all out.
        """
        events: dict[str, list[dict]] = defaultdict(list)
        for market in markets:
            events[market["event_ticker"]].append(market)

        earliest_close = datetime.now(timezone.utc) + timedelta(hours=self._cfg.min_time_to_expiry_hours)

        def tradable(market: dict) -> bool:
            closes = parse_time(market.get("close_time"))
            return (
                market["_mutually_exclusive"]
                and market["_whole_cents"]
                and market.get("status") == "active"
                and (closes is None or closes > earliest_close)
            )

        return {
            event: brackets
            for event, brackets in events.items()
            if len(brackets) >= 2 and all(tradable(m) for m in brackets)
        }

    def _looks_promising(self, brackets: list[dict]) -> bool:
        """Cheap check on the quotes from the market list, before fetching orderbooks."""
        asks = [m["yes_ask"] for m in brackets]
        bids = [m["yes_bid"] for m in brackets]
        return (all(asks) and sum(asks) < 105) or sum(bids) > 95

    async def _analyze(self, event: str, markets: list[dict]) -> list[Opportunity]:
        """Fetch every bracket's orderbook and return the arbitrages that are really there."""
        limit = asyncio.Semaphore(5)

        async def fetch(market: dict) -> Bracket:
            async with limit:
                return market, await self.client.get_market_orderbook(market["ticker"])

        # If any orderbook fails this raises, and the whole event is skipped.
        brackets = await asyncio.gather(*(fetch(m) for m in markets))

        found = [
            self._opportunity(event, "ladder_buy", self.buy_legs(brackets)),
            self._opportunity(event, "ladder_sell", self.sell_legs(brackets)),
        ]
        return [o for o in found if o]

    def buy_legs(self, brackets: list[Bracket]) -> list[StrategySignal]:
        """YES on every bracket at its ask. Empty unless every bracket has enough on offer."""
        count = self._cfg.contracts_per_bracket
        if any(book.best_yes_ask is None or book.ask_size < count for _, book in brackets):
            return []
        return [self._leg(market, "yes", book.best_yes_ask) for market, book in brackets]

    def sell_legs(self, brackets: list[Bracket]) -> list[StrategySignal]:
        """NO on every bracket that has a YES bid big enough to hit."""
        count = self._cfg.contracts_per_bracket
        return [
            self._leg(market, "no", 100 - book.best_yes_bid)
            for market, book in brackets
            if book.best_yes_bid is not None and book.bid_size >= count
        ]

    def _leg(self, market: dict, side: str, price_cents: int) -> StrategySignal:
        return StrategySignal(
            strategy=self.name,
            ticker=market["ticker"],
            side=side,
            price_cents=price_cents,
            count=self._cfg.contracts_per_bracket,
            post_only=False,
            title=market.get("yes_sub_title") or market.get("title", ""),
        )

    def _opportunity(self, event: str, kind: str, legs: list[StrategySignal]) -> Optional[Opportunity]:
        """Wrap the legs as an opportunity if the edge after fees clears the minimum."""
        if len(legs) < 2:
            return None

        count = self._cfg.contracts_per_bracket
        # Buying every YES pays $1 once. Buying NO on n brackets pays at least n - 1 times.
        payout = 100 * count * (1 if kind == "ladder_buy" else len(legs) - 1)
        cost = sum(leg.cost_cents for leg in legs)
        fees = sum(calculate_taker_fee(leg.price_cents, leg.count) for leg in legs)
        edge = payout - cost - fees
        if edge < self._cfg.min_edge_cents * count:
            return None

        market = self.client.market(legs[0].ticker) or {}
        return Opportunity(
            id=f"{self.name}:{event}:{kind}",
            strategy=self.name,
            kind=kind,
            title=market.get("_event_title") or event,
            url=market.get("_url", ""),
            edge_cents=edge,
            closes_at=parse_time(market.get("close_time")),
            numbers={"cost": cost, "fees": fees, "payout": payout},
            legs=legs,
        )
