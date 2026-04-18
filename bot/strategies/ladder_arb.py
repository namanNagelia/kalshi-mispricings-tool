"""Ladder arbitrage: detect sum(YES asks) < 100 in bracket events."""

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import Orderbook, StrategySignal
from bot.strategies.base import BaseStrategy
from bot.utils import calculate_taker_fee

logger = logging.getLogger("kalshi_bot")


class LadderArbStrategy(BaseStrategy):
    """Detects arbitrage in weather ladder bracket events.

    In a bracket event (e.g., "High temp in NYC"), all brackets partition
    the outcome space. The sum of all YES prices must equal ~100c.

    Full buy arb: if sum(all asks) < 100 - min_edge (after fees) → buy all brackets.
    Partial buy arb: if sum(top N asks) < 100 - min_edge → buy top N brackets.
      Note: partial buy is NOT riskless — uncovered bracket winning = total loss.
    Sell arb (full or partial): if sum(top N bids) > 100 + min_edge → sell.
      Partial sell IS strictly safe — uncovered bracket winning = extra profit.

    Uses taker execution (post_only=False) to cross the spread and lock in the arb.
    Only scans weather/climate markets (configurable via categories).
    """

    name = "ladder_arb"

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        super().__init__(config, client, db)
        self._cfg = config.strategies.ladder_arb

    def update_interval(self) -> int:
        return self._cfg.scan_interval_sec

    async def _get_target_markets(self) -> list:
        """Override base to filter by ladder-arb-specific categories (weather only)."""
        arb_categories = set(self._cfg.categories)
        prefixes = self.config.market_filters.series_prefixes

        all_markets = await self.client.get_all_markets_via_events(
            categories=arb_categories,
            status="open",
        )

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
            if min_vol > 0 and (m.get("volume", 0) or 0) < min_vol:
                continue
            if min_oi > 0 and (m.get("open_interest", 0) or 0) < min_oi:
                continue
            seen.add(ticker)
            filtered.append(m)

        return filtered

    async def generate_signals(self) -> list[StrategySignal]:
        signals = []
        markets = await self._get_target_markets()

        # Group markets by event_ticker (only mutually_exclusive events are arb candidates)
        events: dict[str, list] = defaultdict(list)
        for m in markets:
            if isinstance(m, dict):
                event_ticker = m.get("event_ticker", "")
                # Only mutually exclusive events can have ladder arbs
                if not m.get("_mutually_exclusive", False):
                    continue
            else:
                event_ticker = getattr(m, 'event_ticker', "")
            if event_ticker:
                events[event_ticker].append(m)

        # Pre-screen: only analyze events where sum of asks looks promising
        promising_events = {}
        for event_ticker, bracket_markets in events.items():
            if len(bracket_markets) < 2:
                continue
            # Quick check using pre-populated yes_ask from events API
            total_ask = 0
            all_have_data = True
            for m in bracket_markets:
                ask = m.get("yes_ask") if isinstance(m, dict) else None
                if ask is None or ask <= 0:
                    all_have_data = False
                    break
                total_ask += ask
            if all_have_data and total_ask < 100 + 5:  # generous pre-filter
                promising_events[event_ticker] = bracket_markets

        logger.info("Ladder scan: %d markets, %d events, %d promising", len(markets), len(events), len(promising_events))

        for event_ticker, bracket_markets in promising_events.items():
            try:
                event_signals = await self._analyze_event(event_ticker, bracket_markets)
                signals.extend(event_signals)
            except Exception as e:
                logger.warning("Ladder arb analysis failed for %s: %s", event_ticker, e)

        if signals:
            logger.info("Ladder arb generated %d signals", len(signals))
            await self.db.increment_strategy_stat(self.name, "signals_generated", len(signals))

        return signals

    async def _analyze_event(self, event_ticker: str, bracket_markets: list) -> list[StrategySignal]:
        """Analyze a single bracket event for arbitrage."""
        signals = []

        # Check expiry — skip events closing soon
        min_expiry = datetime.now(timezone.utc) + timedelta(hours=self._cfg.min_time_to_expiry_hours)
        for m in bracket_markets:
            close_time = m.get("close_time") if isinstance(m, dict) else getattr(m, 'close_time', None)
            if close_time and isinstance(close_time, str):
                try:
                    close_dt = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                    if close_dt < min_expiry:
                        return signals
                except ValueError:
                    pass

        # Fetch orderbooks with limited concurrency (avoid 429 floods)
        tickers = [m.get("ticker", "") if isinstance(m, dict) else getattr(m, 'ticker', "") for m in bracket_markets]
        sem = asyncio.Semaphore(5)  # max 5 concurrent fetches

        async def _fetch_ob(t):
            async with sem:
                return await self.client.get_market_orderbook(t)

        orderbook_tasks = [_fetch_ob(t) for t in tickers]
        orderbooks = await asyncio.gather(*orderbook_tasks, return_exceptions=True)

        # ALL brackets must have valid orderbooks — no cherry-picking on fetch errors
        all_brackets: list[tuple[str, Orderbook]] = []
        for ticker, ob in zip(tickers, orderbooks):
            if isinstance(ob, Exception):
                logger.warning("Failed to fetch orderbook for %s, skipping event %s", ticker, event_ticker)
                return signals  # Can't compute arb without all brackets
            all_brackets.append((ticker, ob))

        if len(all_brackets) < 2:
            return signals

        asks_sum = sum(ob.best_yes_ask for _, ob in all_brackets if ob.best_yes_ask is not None)
        bids_sum = sum(ob.best_yes_bid for _, ob in all_brackets if ob.best_yes_bid is not None)
        logger.info("  %s: %d brackets, sum(asks)=%dc, sum(bids)=%dc", event_ticker, len(all_brackets), asks_sum, bids_sum)

        # Build ticker → title mapping from bracket markets
        title_map = {}
        for m in bracket_markets:
            t = m.get("ticker", "") if isinstance(m, dict) else getattr(m, "ticker", "")
            title_map[t] = m.get("title", "") if isinstance(m, dict) else getattr(m, "title", "")

        # --- Buy arb: try full first, then partial ---
        buy_arb_signals = self._check_buy_arb(event_ticker, all_brackets, title_map)
        signals.extend(buy_arb_signals)

        # --- Sell arb: try full first, then partial ---
        sell_arb_signals = self._check_sell_arb(event_ticker, all_brackets, title_map)
        signals.extend(sell_arb_signals)

        return signals

    def _check_buy_arb(self, event_ticker: str, brackets: list[tuple[str, Orderbook]], title_map: dict[str, str] = None) -> list[StrategySignal]:
        """Check buy arb: buying YES on brackets where sum(asks) < 100.

        Tries full arb first (all brackets). If that fails, tries partial arb
        using top N brackets sorted by ask descending (highest probability first).
        """
        signals = []
        title_map = title_map or {}

        # Filter brackets that have valid asks
        valid = [(t, ob) for t, ob in brackets if ob.best_yes_ask is not None]
        if len(valid) < 2:
            return signals

        # Try full arb first (all brackets)
        full_signals = self._try_buy_subset(event_ticker, valid, title_map)
        if full_signals:
            return full_signals

        # Full arb failed — try partial with top N brackets by ask descending
        # (highest ask = highest probability = most likely to win)
        max_partial = self._cfg.partial_max_brackets
        if len(valid) <= max_partial:
            return signals  # Already tried all brackets above

        sorted_by_ask = sorted(valid, key=lambda x: x[1].best_yes_ask, reverse=True)
        partial = sorted_by_ask[:max_partial]
        partial_signals = self._try_buy_subset(event_ticker, partial, title_map, partial=True)
        return partial_signals

    def _try_buy_subset(self, event_ticker: str, subset: list[tuple[str, Orderbook]], title_map: dict[str, str], partial: bool = False) -> list[StrategySignal]:
        """Try a buy arb on a subset of brackets."""
        signals = []
        total_ask = 0
        total_fee = 0

        for ticker, ob in subset:
            total_ask += ob.best_yes_ask
            total_fee += calculate_taker_fee(ob.best_yes_ask, self._cfg.contracts_per_bracket)

        gross_edge = 100 - total_ask
        net_edge = gross_edge - total_fee

        if net_edge >= self._cfg.min_edge_cents:
            arb_type = "partial buy" if partial else "buy"
            logger.info(
                "%s ARB detected on %s: %d brackets, sum(asks)=%dc, gross_edge=%dc, fees=%dc, net_edge=%dc",
                arb_type.upper(), event_ticker, len(subset), total_ask, gross_edge, total_fee, net_edge,
            )
            for ticker, ob in subset:
                signals.append(StrategySignal(
                    strategy=self.name,
                    ticker=ticker,
                    side="yes",
                    action="buy",
                    price_cents=ob.best_yes_ask,
                    count=self._cfg.contracts_per_bracket,
                    reason=f"Ladder {arb_type} arb: {len(subset)}bkts sum={total_ask}c, net_edge={net_edge}c (fees={total_fee}c)",
                    post_only=False,
                    event_ticker=event_ticker,
                    title=title_map.get(ticker, ""),
                ))

        return signals

    def _check_sell_arb(self, event_ticker: str, brackets: list[tuple[str, Orderbook]], title_map: dict[str, str] = None) -> list[StrategySignal]:
        """Check sell arb: selling YES on brackets where sum(bids) > 100.

        Partial sell is STRICTLY safe: if an uncovered bracket wins,
        ALL your NO positions pay out = extra profit beyond the arb edge.
        Tries full arb first, then partial with top N brackets by bid descending.
        """
        signals = []
        title_map = title_map or {}

        # Filter brackets that have valid bids
        valid = [(t, ob) for t, ob in brackets if ob.best_yes_bid is not None]
        if len(valid) < 2:
            return signals

        # Try full arb first (all brackets)
        full_signals = self._try_sell_subset(event_ticker, valid, title_map)
        if full_signals:
            return full_signals

        # Full arb failed — try partial with top N by bid descending
        max_partial = self._cfg.partial_max_brackets
        if len(valid) <= max_partial:
            return signals

        sorted_by_bid = sorted(valid, key=lambda x: x[1].best_yes_bid, reverse=True)
        partial = sorted_by_bid[:max_partial]
        partial_signals = self._try_sell_subset(event_ticker, partial, title_map, partial=True)
        return partial_signals

    def _try_sell_subset(self, event_ticker: str, subset: list[tuple[str, Orderbook]], title_map: dict[str, str], partial: bool = False) -> list[StrategySignal]:
        """Try a sell arb on a subset of brackets."""
        signals = []
        total_bid = 0
        total_fee = 0

        for ticker, ob in subset:
            total_bid += ob.best_yes_bid
            no_price = 100 - ob.best_yes_bid
            total_fee += calculate_taker_fee(no_price, self._cfg.contracts_per_bracket)

        gross_edge = total_bid - 100
        net_edge = gross_edge - total_fee

        if net_edge >= self._cfg.min_edge_cents:
            arb_type = "partial sell" if partial else "sell"
            logger.info(
                "%s ARB detected on %s: %d brackets, sum(bids)=%dc, gross_edge=%dc, fees=%dc, net_edge=%dc",
                arb_type.upper(), event_ticker, len(subset), total_bid, gross_edge, total_fee, net_edge,
            )
            for ticker, ob in subset:
                no_price = 100 - ob.best_yes_bid
                if 1 <= no_price <= 99:
                    signals.append(StrategySignal(
                        strategy=self.name,
                        ticker=ticker,
                        side="no",
                        action="buy",
                        price_cents=no_price,
                        count=self._cfg.contracts_per_bracket,
                        reason=f"Ladder {arb_type} arb: {len(subset)}bkts sum={total_bid}c, net_edge={net_edge}c (fees={total_fee}c)",
                        post_only=False,
                        event_ticker=event_ticker,
                        title=title_map.get(ticker, ""),
                    ))

        return signals
