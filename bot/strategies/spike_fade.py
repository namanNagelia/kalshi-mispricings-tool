"""Spike fade: monitor price spikes and fade overreactions."""

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.strategies.base import BaseStrategy

logger = logging.getLogger("kalshi_bot")


class SpikeFadeStrategy(BaseStrategy):
    """Fades sudden price spikes by placing limit orders in the opposite direction.

    Monitors price changes over a short window. If a price moves more than
    the threshold in either direction, places a limit order to fade the move.

    Disabled by default — requires WebSocket or frequent polling.
    """

    name = "spike_fade"

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        super().__init__(config, client, db)
        self._cfg = config.strategies.spike_fade
        # Circular buffer: {ticker: deque of (timestamp, price)}
        self._price_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=100))
        self._tracked_tickers: list[str] = []

    def update_interval(self) -> int:
        return 5  # Poll every 5 seconds when enabled

    async def generate_signals(self) -> list[StrategySignal]:
        signals = []

        # Discover tickers to track if we haven't yet
        if not self._tracked_tickers:
            markets = await self._get_target_markets()
            self._tracked_tickers = []
            for m in markets[:20]:  # Track at most 20 for polling
                ticker = m.ticker if hasattr(m, 'ticker') else m.get("ticker", "")
                if ticker:
                    self._tracked_tickers.append(ticker)

        # Fetch current prices
        for ticker in self._tracked_tickers:
            try:
                ob = await self.client.get_market_orderbook(ticker)
                if ob.best_yes_bid is not None and ob.best_yes_ask is not None:
                    mid = (ob.best_yes_bid + ob.best_yes_ask) // 2
                    now = time.monotonic()
                    self._price_history[ticker].append((now, mid))

                    signal = self._check_spike(ticker, ob)
                    if signal:
                        signals.append(signal)
            except Exception as e:
                logger.debug("Spike fade fetch failed for %s: %s", ticker, e)

        if signals:
            logger.info("Spike fade generated %d signals", len(signals))
            await self.db.increment_strategy_stat(self.name, "signals_generated", len(signals))

        return signals

    def _check_spike(self, ticker: str, orderbook) -> Optional[StrategySignal]:
        """Check if a price spike occurred in the recent window."""
        history = self._price_history[ticker]
        if len(history) < 2:
            return None

        now_ts = history[-1][0]
        current_price = history[-1][1]
        window = self._cfg.spike_window_sec

        # Find the oldest price within the window
        oldest_in_window = None
        for ts, price in history:
            if now_ts - ts <= window:
                oldest_in_window = price
                break

        if oldest_in_window is None:
            return None

        move = current_price - oldest_in_window

        if abs(move) < self._cfg.spike_threshold_cents:
            return None

        # Fade the move
        if move > 0:
            # Price spiked UP — fade by buying NO (selling YES)
            fade_price = 100 - current_price + (self._cfg.stop_loss_cents // 2)
            if not (1 <= fade_price <= 99):
                return None
            return StrategySignal(
                strategy=self.name,
                ticker=ticker,
                side="no",
                action="buy",
                price_cents=fade_price,
                count=self._cfg.fade_size,
                reason=f"Spike fade: +{move}c in {window}s, fading at no@{fade_price}c",
                post_only=True,
            )
        else:
            # Price spiked DOWN — fade by buying YES
            fade_price = current_price - (self._cfg.stop_loss_cents // 2)
            if not (1 <= fade_price <= 99):
                return None
            return StrategySignal(
                strategy=self.name,
                ticker=ticker,
                side="yes",
                action="buy",
                price_cents=fade_price,
                count=self._cfg.fade_size,
                reason=f"Spike fade: {move}c in {window}s, fading at yes@{fade_price}c",
                post_only=True,
            )
