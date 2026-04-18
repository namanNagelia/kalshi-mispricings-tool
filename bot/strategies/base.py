"""Abstract base strategy."""

import abc
import logging
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal

logger = logging.getLogger("kalshi_bot")


class BaseStrategy(abc.ABC):
    """Abstract base for all trading strategies."""

    name: str = "base"

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        self.config = config
        self.client = client
        self.db = db
        self.order_manager = None  # Set by scheduler after construction
        self.scheduler = None      # Set by scheduler after construction
        # For test compatibility
        self._allowed_series: Optional[set[str]] = None
        self._series_discovered = False

    @abc.abstractmethod
    async def generate_signals(self) -> list[StrategySignal]:
        ...

    @abc.abstractmethod
    def update_interval(self) -> int:
        ...

    async def cleanup(self):
        pass

    async def _get_target_markets(self) -> list:
        """Fetch all open markets via the events endpoint, filtered by category.

        Uses the events API with nested markets (~19 pages vs 1000+).
        Category filtering is done client-side using event metadata.
        """
        categories = set(self.config.market_filters.categories)
        prefixes = self.config.market_filters.series_prefixes

        all_markets = await self.client.get_all_markets_via_events(
            categories=categories,
            status="open",
        )

        # Deduplicate and filter by series prefix, volume, open interest
        min_vol = self.config.market_filters.min_volume
        min_oi = self.config.market_filters.min_open_interest
        filtered = []
        seen: set[str] = set()
        for m in all_markets:
            ticker = m.get("ticker", "")
            series = m.get("_series_ticker", "")
            if not ticker or ticker in seen:
                continue
            if prefixes and not any(series.startswith(p) for p in prefixes):
                continue
            # Filter by volume/liquidity
            if min_vol > 0 and (m.get("volume", 0) or 0) < min_vol:
                continue
            if min_oi > 0 and (m.get("open_interest", 0) or 0) < min_oi:
                continue
            seen.add(ticker)
            filtered.append(m)

        return filtered
