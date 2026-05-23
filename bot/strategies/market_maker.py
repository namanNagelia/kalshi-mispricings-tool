"""Market maker: bid just inside a wide spread, then offer it back at the ask."""

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

from bot.models import Opportunity, Orderbook, Position, StrategySignal
from bot.strategies.base import BaseStrategy
from bot.utils import parse_time

logger = logging.getLogger("kalshi_bot")

MAX_SHOWN = 12  # each one costs an orderbook request per scan


class MarketMakerStrategy(BaseStrategy):
    """Finds wide spreads. The entry is a post-only bid one cent above the best bid.

    Once the bid fills, `exit_quote` prices the other side. Both orders rest
    on the book, so neither pays a taker fee.
    """

    name = "market_maker"
    label = "Wide spreads"

    def __init__(self, config, client):
        super().__init__(config, client)
        self._cfg = config.strategies.market_maker

    def update_interval(self) -> int:
        return self._cfg.scan_interval_sec

    async def scan(self) -> list[Opportunity]:
        filters = self.config.market_filters
        markets = await self.client.get_all_markets_via_events(categories=set(filters.categories))

        candidates = [m for m in markets if self._worth_a_look(m)]
        candidates.sort(key=lambda m: m["volume"], reverse=True)

        found = []
        for market in candidates[:MAX_SHOWN]:
            opportunity = await self._price(market)
            if opportunity:
                found.append(opportunity)

        self.last_scan = (
            f"{len(candidates)} markets quoted {self._cfg.min_spread_cents}c wide or more, "
            f"{len(found)} still that wide on the live book"
        )
        return found

    async def refresh(self, opportunity: Opportunity) -> Optional[Opportunity]:
        market = self.client.market(opportunity.legs[0].ticker)
        return await self._price(market) if market else None

    def _worth_a_look(self, market: dict) -> bool:
        """Cheap filter on the quote that came with the market list."""
        filters = self.config.market_filters
        if not market["_whole_cents"] or not market["yes_bid"] or not market["yes_ask"]:
            return False
        if market["yes_ask"] - market["yes_bid"] < self._cfg.min_spread_cents:
            return False
        if market["volume"] < filters.min_volume or market["open_interest"] < filters.min_open_interest:
            return False
        if filters.max_volume and market["volume"] > filters.max_volume:
            return False
        if filters.series_prefixes and not market["_series_ticker"].startswith(tuple(filters.series_prefixes)):
            return False
        if self._cfg.max_days_to_expiry:
            closes = parse_time(market.get("close_time"))
            latest = datetime.now(timezone.utc) + timedelta(days=self._cfg.max_days_to_expiry)
            if closes and closes > latest:
                return False
        return True

    async def _price(self, market: dict) -> Optional[Opportunity]:
        """Build the opportunity from the live orderbook, if the spread is still there."""
        book = await self.client.get_market_orderbook(market["ticker"])
        if book.spread is None or book.spread < self._cfg.min_spread_cents:
            return None

        our_bid = book.best_yes_bid + 1
        count = self._cfg.contracts_per_side
        return Opportunity(
            id=f"{self.name}:{market['ticker']}",
            strategy=self.name,
            kind="spread",
            title=market.get("title") or market["ticker"],
            url=market["_url"],
            edge_cents=(book.best_yes_ask - our_bid) * count,
            closes_at=parse_time(market.get("close_time")),
            numbers={"bid": book.best_yes_bid, "ask": book.best_yes_ask},
            legs=[StrategySignal(
                strategy=self.name,
                ticker=market["ticker"],
                side="yes",
                price_cents=our_bid,
                count=count,
                post_only=True,
                title=market.get("yes_sub_title", ""),
            )],
        )

    def exit_quote(self, position: Position, book: Orderbook) -> StrategySignal:
        """The resting order that sells a filled YES position.

        Offers at the best ask when that is above cost, otherwise one cent
        over cost. Selling YES is sent as buying NO at 100 minus the price.
        """
        cost = math.ceil(position.cost_cents / position.count)
        if book.best_yes_ask is not None and book.best_yes_ask > cost:
            sell_at = book.best_yes_ask
        else:
            sell_at = cost + 1
        sell_at = min(sell_at, 99)
        return StrategySignal(
            strategy=self.name,
            ticker=position.ticker,
            side="no",
            price_cents=100 - sell_at,
            count=position.count,
            post_only=True,
        )
