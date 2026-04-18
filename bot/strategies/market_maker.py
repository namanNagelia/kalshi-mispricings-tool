"""Buy-then-sell market maker: captures spread profit.

Scans ALL markets. Simple flow:
1. Find spread > min_spread_cents → place buy at best_bid + 1 (post_only)
2. If not filled in buy_timeout_sec (2 min) → cancel
3. The MOMENT a buy fills → place sell at profitable price (post_only)
"""

import logging
from datetime import datetime, timedelta, timezone

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.strategies.base import BaseStrategy
from bot.utils import attr

logger = logging.getLogger("kalshi_bot")


class MarketMakerStrategy(BaseStrategy):
    """Buy at bid, sell at ask. Profit = spread - 2c (penny-jump both sides).

    No category filter — trades any market with enough spread.
    Sequential: buy first, sell only after fill. Never exposed two-sided.
    """

    name = "market_maker"

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        super().__init__(config, client, db)
        self._cfg = config.strategies.market_maker
        self._cooldowns: dict[str, datetime] = {}  # ticker → time of last cancel

    def update_interval(self) -> int:
        return self._cfg.scan_interval_sec

    async def _get_target_markets(self) -> list:
        """Get target markets. If manual tickers are set, fetch only those."""
        # Check for manual tickers from scheduler
        manual = set()
        if self.scheduler and self.scheduler.manual_tickers:
            manual = set(self.scheduler.manual_tickers)

        if manual:
            return await self._get_manual_markets(manual)

        # Normal auto-scan mode
        all_categories = set(self.config.market_filters.categories)
        prefixes = self.config.market_filters.series_prefixes

        all_markets = await self.client.get_all_markets_via_events(
            categories=all_categories,
            status="open",
        )

        min_vol = self.config.market_filters.min_volume
        max_vol = self.config.market_filters.max_volume
        min_oi = self.config.market_filters.min_open_interest
        filtered = []
        seen: set[str] = set()
        for m in all_markets:
            ticker = m.get("ticker", "")
            series = m.get("_series_ticker", "")
            vol = m.get("volume", 0) or 0
            if not ticker or ticker in seen:
                continue
            if prefixes and not any(series.startswith(p) for p in prefixes):
                continue
            if min_vol > 0 and vol < min_vol:
                continue
            if max_vol > 0 and vol > max_vol:
                continue
            if min_oi > 0 and (m.get("open_interest", 0) or 0) < min_oi:
                continue
            seen.add(ticker)
            filtered.append(m)

        return filtered

    async def _get_manual_markets(self, tickers: set[str]) -> list:
        """Fetch market data for manually-selected tickers (no category/volume filter)."""
        all_markets = await self.client.get_all_markets_via_events(
            categories=None,
            status="open",
        )

        result = []
        found = set()
        for m in all_markets:
            ticker = m.get("ticker", "")
            if ticker in tickers:
                result.append(m)
                found.add(ticker)

        missing = tickers - found
        if missing:
            logger.warning("Manual tickers not found (closed or invalid): %s", missing)

        logger.info("MM manual mode: %d/%d tickers found", len(found), len(tickers))
        return result

    async def generate_signals(self) -> list[StrategySignal]:
        signals = []

        markets = await self._get_target_markets()
        manual_mode = self.scheduler and bool(self.scheduler.manual_tickers)

        if manual_mode:
            # Manual mode: skip pre-filtering, use all returned markets as candidates
            candidates = markets
            candidate_tickers = {attr(m, "ticker", "") for m in candidates}
            logger.info("MM manual mode: %d tickers targeted", len(candidates))
        else:
            # Auto-scan: pre-filter using events API bid/ask for spread + expiry
            max_days = self._cfg.max_days_to_expiry
            expiry_cutoff = (datetime.now(timezone.utc) + timedelta(days=max_days)) if max_days > 0 else None
            candidates = []
            skipped_expiry = 0
            skipped_no_spread = 0
            for m in markets:
                ticker = attr(m, "ticker", "")
                if not ticker:
                    continue
                if expiry_cutoff:
                    close_time = m.get("close_time") if isinstance(m, dict) else None
                    if close_time and isinstance(close_time, str):
                        try:
                            close_dt = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                            if close_dt > expiry_cutoff:
                                skipped_expiry += 1
                                continue
                        except (ValueError, TypeError):
                            pass
                yes_bid = m.get("yes_bid") if isinstance(m, dict) else None
                yes_ask = m.get("yes_ask") if isinstance(m, dict) else None
                if yes_bid is not None and yes_ask is not None and yes_bid > 0 and yes_ask > 0:
                    spread = yes_ask - yes_bid
                    if spread >= self._cfg.min_spread_cents:
                        candidates.append(m)
                    else:
                        skipped_no_spread += 1
                else:
                    skipped_no_spread += 1

            candidates.sort(key=lambda m: m.get("volume", 0) or 0, reverse=True)
            max_scan = 100
            candidates = candidates[:max_scan]
            candidate_tickers = {attr(m, "ticker", "") for m in candidates}

            # Log top 5 markets by spread
            all_with_spread = []
            for m in markets:
                t = attr(m, "ticker", "")
                if not t:
                    continue
                if expiry_cutoff:
                    ct = m.get("close_time") if isinstance(m, dict) else None
                    if ct and isinstance(ct, str):
                        try:
                            if datetime.fromisoformat(ct.replace("Z", "+00:00")) > expiry_cutoff:
                                continue
                        except (ValueError, TypeError):
                            pass
                yb = m.get("yes_bid") if isinstance(m, dict) else None
                ya = m.get("yes_ask") if isinstance(m, dict) else None
                if yb and ya and yb > 0 and ya > 0:
                    all_with_spread.append((ya - yb, t))
            all_with_spread.sort(reverse=True)
            top5 = all_with_spread[:5]
            top5_str = ", ".join(f"{t}({s}c)" for s, t in top5)

            logger.info("MM scan: %d vol-filtered → %d after expiry (%dd) → %d with spread >= %dc  (skipped: %d expiry, %d spread)",
                         len(markets), len(markets) - skipped_expiry, max_days,
                         len(candidates), self._cfg.min_spread_cents,
                         skipped_expiry, skipped_no_spread)
            logger.info("MM top 5 spreads: %s", top5_str or "none")

        # Get existing resting orders and positions
        resting_orders = await self.db.get_resting_orders(strategy=self.name)
        positions = await self.db.get_all_positions()

        # Index resting orders by ticker
        resting_by_ticker: dict[str, list[dict]] = {}
        for order in resting_orders:
            resting_by_ticker.setdefault(order["ticker"], []).append(order)

        # Index positions by ticker
        pos_by_ticker = {p["ticker"]: p for p in positions}

        # ── STEP 1: Sell on fill ──────────────────────────────────────
        # For any ticker where we hold YES inventory, place a sell order.
        # If spread is wide, sell at ask-1 for max profit.
        # If spread is tight, fall back to avg_price+1 (take 1c profit and exit).
        tickers_busy: set[str] = set()  # tickers with positions or pending sells

        for pos in positions:
            ticker = pos["ticker"]
            yes_count = pos["yes_count"]
            avg_price = pos["avg_price_cents"]

            if yes_count <= 0 or avg_price <= 0:
                continue

            tickers_busy.add(ticker)

            # Already have a sell (NO) order resting? Keep it.
            has_sell = any(o["side"] == "no" for o in resting_by_ticker.get(ticker, []))
            if has_sell:
                continue

            # Fetch fresh orderbook to price the sell
            try:
                ob = await self.client.get_market_orderbook(ticker)
            except Exception as e:
                err_str = str(e).lower()
                if "not_found" in err_str or "404" in err_str:
                    logger.info("MM sell: market %s no longer exists, clearing position", ticker)
                    await self.db.upsert_position(ticker, yes_count=0, no_count=0, avg_price_cents=0)
                else:
                    logger.warning("MM sell: can't fetch OB for %s: %s", ticker, e)
                continue

            # Market with empty orderbook is likely settled/closed — skip
            if not ob.yes_bids and not ob.no_bids and not ob.yes_asks and not ob.no_asks:
                logger.info("MM sell: orderbook empty for %s, market likely settled — clearing position", ticker)
                await self.db.upsert_position(ticker, yes_count=0, no_count=0, avg_price_cents=0)
                continue

            # Sell at the ask to capture the spread.
            # Fallback to avg_price+1 if no ask available.
            sell_price = None
            if ob.best_yes_ask is not None and ob.best_yes_ask > int(avg_price):
                sell_price = ob.best_yes_ask

            # Fallback: sell at avg_price + 1 (take 1c profit and move on)
            if sell_price is None:
                sell_price = int(avg_price) + 1

            if sell_price > 99:
                sell_price = 99
            if sell_price <= 0:
                continue

            no_price = 100 - sell_price
            if not (1 <= no_price <= 99):
                continue

            profit_cents = sell_price - avg_price
            event_ticker = ""
            title = ""
            for m in candidates:
                if attr(m, "ticker", "") == ticker:
                    event_ticker = attr(m, "event_ticker", "")
                    title = attr(m, "title", "")
                    break
            # Also check all markets (position might not be in current candidates)
            if not event_ticker:
                for m in markets:
                    if attr(m, "ticker", "") == ticker:
                        event_ticker = attr(m, "event_ticker", "")
                        title = attr(m, "title", "")
                        break

            signals.append(StrategySignal(
                strategy=self.name,
                ticker=ticker,
                side="no",
                action="buy",
                price_cents=no_price,
                count=yes_count,
                reason=f"MM SELL: bought@{avg_price:.0f}c, sell@{sell_price}c, profit={profit_cents:.0f}c",
                post_only=True,
                event_ticker=event_ticker,
                title=title,
            ))
            logger.info("MM SELL %s: %d YES bought@%dc → sell@%dc (profit=%dc, spread=%s)",
                        ticker, yes_count, int(avg_price), sell_price, int(profit_cents),
                        ob.spread if ob.spread is not None else "N/A")

        # ── STEP 2: Cancel buy orders if timeout / spread gone / not at market ──
        now = datetime.now(timezone.utc)
        for order in resting_orders:
            ticker = order["ticker"]
            side = order["side"]

            # Only manage buy (YES) orders, not sell (NO) orders
            if side != "yes":
                continue

            cancel_reason = None

            # Check timeout
            created_at_str = order.get("created_at", "")
            if created_at_str:
                try:
                    created_at = datetime.strptime(created_at_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                    age_sec = (now - created_at).total_seconds()
                    if age_sec > self._cfg.buy_timeout_sec:
                        cancel_reason = f"timeout ({int(age_sec)}s > {self._cfg.buy_timeout_sec}s)"
                except (ValueError, TypeError):
                    pass

            # Check if spread disappeared or our order is no longer competitive
            if cancel_reason is None:
                try:
                    ob = await self.client.get_market_orderbook(ticker)
                    if ob.spread is not None and ob.spread < self._cfg.min_spread_cents:
                        cancel_reason = f"spread narrowed to {ob.spread}c"
                    elif ob.best_yes_bid is not None:
                        our_price = order.get("price_cents", 0)
                        if our_price < ob.best_yes_bid:
                            cancel_reason = f"outbid (ours={our_price}c, market={ob.best_yes_bid}c)"
                except Exception:
                    pass  # can't fetch OB, leave order alone

            if cancel_reason and self.order_manager is not None:
                await self.order_manager.cancel_all_orders(strategy=self.name, ticker=ticker)
                self._cooldowns[ticker] = now
                logger.info("MM: canceled buy for %s — %s", ticker, cancel_reason)

        # ── STEP 3: Cancel orders for tickers no longer in candidates ──
        if self.order_manager is not None:
            for ticker, orders in resting_by_ticker.items():
                # Only cancel buy-side orders for non-candidates.
                # Keep sell orders alive (they're for existing positions).
                if ticker not in candidate_tickers and ticker not in tickers_busy:
                    for order in orders:
                        if order["side"] == "yes":
                            await self.order_manager.cancel_all_orders(strategy=self.name, ticker=ticker)
                            logger.debug("Canceled stale MM buy for %s (not in candidates)", ticker)
                            break

        # ── STEP 4: Place new buy orders ──────────────────────────────
        # Only for candidates without pending orders or positions.
        # Respect max_active_markets to avoid blowing exposure.
        # Clean up expired cooldowns
        expired = [t for t, ts in self._cooldowns.items()
                   if (now - ts).total_seconds() > self._cfg.buy_cooldown_sec]
        for t in expired:
            del self._cooldowns[t]

        tickers_with_orders = set(resting_by_ticker.keys())
        active_count = len(tickers_busy) + len(tickers_with_orders - tickers_busy)

        for market_data in candidates:
            # Stop if we're at the active market limit
            if active_count >= self._cfg.max_active_markets:
                break

            ticker = attr(market_data, "ticker", "")
            if not ticker:
                continue
            if ticker in tickers_with_orders or ticker in tickers_busy:
                continue
            if ticker in self._cooldowns:
                continue

            # Check inventory limit
            pos = pos_by_ticker.get(ticker)
            current_yes = pos["yes_count"] if pos else 0
            if current_yes >= self._cfg.max_inventory_per_market:
                continue

            try:
                ob = await self.client.get_market_orderbook(ticker)
            except Exception:
                continue

            if ob.spread is None or ob.spread < self._cfg.min_spread_cents:
                logger.info("MM skip %s: live spread=%sc (need %dc)", ticker, ob.spread, self._cfg.min_spread_cents)
                continue
            if ob.best_yes_bid is None:
                continue

            our_bid = ob.best_yes_bid + 1  # penny-jump the bid
            if not (1 <= our_bid <= 99):
                continue

            event_ticker = attr(market_data, "event_ticker", "")
            title = attr(market_data, "title", "")

            signals.append(StrategySignal(
                strategy=self.name,
                ticker=ticker,
                side="yes",
                action="buy",
                price_cents=our_bid,
                count=self._cfg.contracts_per_side,
                reason=f"MM BUY: spread={ob.spread}c, bid@{our_bid}c",
                post_only=True,
                event_ticker=event_ticker,
                title=title,
            ))
            active_count += 1

        if signals:
            logger.info("Market maker generated %d signals", len(signals))
            await self.db.increment_strategy_stat(self.name, "signals_generated", len(signals))

        return signals

    async def cleanup(self):
        """Cancel all resting MM orders on shutdown."""
        if self.order_manager is not None:
            await self.order_manager.cancel_all_orders(strategy=self.name)
        logger.info("Market maker cleaning up")
