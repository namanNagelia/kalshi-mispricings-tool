"""Order execution: paper mode logs, live mode calls API, reconciliation."""

import logging
import uuid
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.utils import calculate_taker_fee, format_cents, format_price

logger = logging.getLogger("kalshi_bot")


class OrderManager:
    """Manages order execution in paper and live modes."""

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        self.config = config
        self.client = client
        self.db = db
        self.mode = config.mode

    async def submit_order(self, signal: StrategySignal) -> tuple[Optional[str], int]:
        """Submit an order based on a strategy signal.

        Returns (order_id, netting_payout_cents). order_id is None on failure.
        """
        if self.mode == "paper":
            return await self._submit_paper(signal)
        else:
            return await self._submit_live(signal)

    async def _submit_paper(self, signal: StrategySignal) -> tuple[str, int]:
        """Paper mode: simulate instant fill, no API call."""
        order_id = f"paper-{uuid.uuid4().hex[:12]}"

        # Calculate fee: 0 for maker (post_only), taker fee otherwise
        fee = 0
        if not signal.post_only:
            fee = calculate_taker_fee(signal.price_cents, signal.count)

        # Insert order as filled
        await self.db.insert_order(
            order_id=order_id,
            ticker=signal.ticker,
            strategy=signal.strategy,
            side=signal.side,
            action=signal.action,
            price_cents=signal.price_cents,
            count=signal.count,
            status="filled",
            mode="paper",
            event_ticker=signal.event_ticker,
            title=signal.title,
        )

        # Insert simulated fill
        fill_id = f"paper-fill-{uuid.uuid4().hex[:12]}"
        await self.db.insert_fill(
            fill_id=fill_id,
            order_id=order_id,
            ticker=signal.ticker,
            strategy=signal.strategy,
            side=signal.side,
            action=signal.action,
            price_cents=signal.price_cents,
            count=signal.count,
            fee_cents=fee,
            event_ticker=signal.event_ticker,
            title=signal.title,
        )

        # Update position (returns payout from netting)
        payout = await self._update_position(signal)

        # Update strategy stats
        await self.db.increment_strategy_stat(signal.strategy, "orders_placed")
        await self.db.increment_strategy_stat(signal.strategy, "orders_filled")
        if fee > 0:
            await self.db.increment_strategy_stat(signal.strategy, "fees_cents", fee)

        logger.info(
            "[PAPER] %s %s %s @ %s x%d (fee=%dc) | %s | %s",
            signal.action.upper(),
            signal.side.upper(),
            signal.ticker,
            format_price(signal.price_cents),
            signal.count,
            fee,
            signal.strategy,
            signal.reason,
        )

        return order_id, payout

    async def _submit_live(self, signal: StrategySignal) -> tuple[Optional[str], int]:
        """Live mode: call the Kalshi API to place the order."""
        try:
            result = await self.client.create_order(
                ticker=signal.ticker,
                action=signal.action,
                side=signal.side,
                count=signal.count,
                price_cents=signal.price_cents,
                post_only=signal.post_only,
            )

            # Extract order_id from response
            order = result.order if hasattr(result, 'order') else result.get("order", {})
            order_id = order.order_id if hasattr(order, 'order_id') else order.get("order_id", "")

            status = "resting"
            if hasattr(order, 'status'):
                status = order.status
            elif isinstance(order, dict):
                status = order.get("status", "resting")

            await self.db.insert_order(
                order_id=order_id,
                ticker=signal.ticker,
                strategy=signal.strategy,
                side=signal.side,
                action=signal.action,
                price_cents=signal.price_cents,
                count=signal.count,
                status=status,
                mode="live",
                event_ticker=signal.event_ticker,
                title=signal.title,
            )

            await self.db.increment_strategy_stat(signal.strategy, "orders_placed")

            logger.info(
                "[LIVE] %s %s %s @ %s x%d | %s | order=%s | %s",
                signal.action.upper(),
                signal.side.upper(),
                signal.ticker,
                format_price(signal.price_cents),
                signal.count,
                signal.strategy,
                order_id,
                signal.reason,
            )

            return order_id, 0  # No netting payout for live (fills come async)

        except Exception as e:
            err_str = str(e).lower()
            if "market_not_found" in err_str or ("404" in err_str and "not found" in err_str):
                logger.warning("Market %s no longer exists, clearing stale position", signal.ticker)
                await self.db.upsert_position(signal.ticker, yes_count=0, no_count=0, avg_price_cents=0)
            else:
                logger.error("Order submission failed: %s | signal=%s", e, signal)
            return None, 0

    async def cancel_all_orders(self, strategy: Optional[str] = None, ticker: Optional[str] = None):
        """Cancel all resting orders, optionally filtered by strategy/ticker."""
        resting_ids = await self.db.get_resting_order_ids(strategy=strategy, ticker=ticker)

        if not resting_ids:
            return

        if self.mode == "paper":
            for oid in resting_ids:
                await self.db.update_order_status(oid, "canceled")
            logger.info("[PAPER] Canceled %d orders", len(resting_ids))
        else:
            # Filter out paper order IDs
            live_ids = [oid for oid in resting_ids if not oid.startswith("paper-")]
            if live_ids:
                try:
                    await self.client.batch_cancel_orders(live_ids)
                except Exception as e:
                    logger.error("Batch cancel failed: %s, trying individual cancels", e)
                    for oid in live_ids:
                        try:
                            await self.client.cancel_order(oid)
                        except Exception as e2:
                            logger.error("Cancel %s failed: %s", oid, e2)

            for oid in resting_ids:
                await self.db.update_order_status(oid, "canceled")
            logger.info("[LIVE] Canceled %d orders", len(resting_ids))

    async def reconcile_orders(self):
        """Reconcile DB order statuses with the API (live mode only).

        Distinguishes between filled and canceled orders by checking
        whether a fill exists for the order.
        """
        if self.mode == "paper":
            return

        try:
            api_orders = await self.client.get_orders(status="resting")
            api_order_ids = set()
            for order in api_orders:
                oid = order.order_id if hasattr(order, 'order_id') else order.get("order_id", "")
                api_order_ids.add(oid)

            # Check DB resting orders that are no longer resting on API
            db_resting = await self.db.get_resting_order_ids()
            for oid in db_resting:
                if oid.startswith("paper-"):
                    continue
                if oid not in api_order_ids:
                    # Check if there's a fill for this order to distinguish filled vs canceled
                    has_fill = await self.db.fill_exists_for_order(oid)
                    if has_fill:
                        await self.db.update_order_status(oid, "filled")
                        logger.info("Reconciled order %s -> filled", oid)
                    else:
                        await self.db.update_order_status(oid, "canceled")
                        logger.info("Reconciled order %s -> canceled (no fill found)", oid)

        except Exception as e:
            logger.error("Order reconciliation failed: %s", e)

    async def reconcile_fills(self):
        """Fetch recent fills from API and insert new ones."""
        if self.mode == "paper":
            return

        try:
            api_fills = await self.client.get_fills(limit=100)
            new_count = 0
            for fill in api_fills:
                # SDK returns Fill objects with fill_id/price, not dicts with trade_id/yes_price
                if isinstance(fill, dict):
                    fill_id = fill.get("fill_id") or fill.get("trade_id", "")
                    ticker = fill.get("ticker", "")
                    side = fill.get("side", "")
                    action = fill.get("action", "")
                    price = fill.get("price") or fill.get("yes_price", 0)
                    count = fill.get("count", 0)
                    order_id = fill.get("order_id", "")
                else:
                    fill_id = getattr(fill, "fill_id", "") or getattr(fill, "trade_id", "") or ""
                    ticker = getattr(fill, "ticker", "") or ""
                    side = getattr(fill, "side", "") or ""
                    action = getattr(fill, "action", "") or ""
                    price = getattr(fill, "price", 0) or getattr(fill, "yes_price", 0) or 0
                    count = getattr(fill, "count", 0) or 0
                    order_id = getattr(fill, "order_id", "") or ""
                if not fill_id:
                    continue
                if await self.db.fill_exists(fill_id):
                    continue

                # Only reconcile fills for orders WE placed (in our DB).
                # Skip fills from previous sessions / manual trades.
                strategy_name = None
                if order_id:
                    order_record = await self.db.get_order_by_id(order_id)
                    if order_record:
                        strategy_name = order_record.get("strategy")
                    else:
                        continue  # not our order — skip
                else:
                    continue  # no order_id — skip

                # API may return price as dollars (0.85) or cents (85)
                price_cents = int(round(price * 100)) if price < 1 else int(price)

                await self.db.insert_fill(
                    fill_id=fill_id,
                    order_id=order_id,
                    ticker=ticker,
                    strategy=strategy_name,
                    side=side,
                    action=action,
                    price_cents=price_cents,
                    count=count,
                    fee_cents=0,
                )

                # Update position tracking so sell signals can be generated
                fill_signal = StrategySignal(
                    strategy=strategy_name or "unknown",
                    ticker=ticker,
                    side=side,
                    action=action,
                    price_cents=price_cents,
                    count=count,
                    post_only=True,
                )
                payout = await self._update_position(fill_signal)
                if payout > 0:
                    logger.info("Fill reconciliation netted %dc payout for %s", payout, ticker)

                new_count += 1

            if new_count:
                logger.info("Reconciled %d new fills", new_count)

        except Exception as e:
            logger.error("Fill reconciliation failed: %s", e)

    async def _update_position(self, signal: StrategySignal) -> int:
        """Update position tracking after a fill, then net off paired YES/NO.

        Returns the payout cents from netting (0 if no netting occurred).
        """
        pos = await self.db.get_position(signal.ticker)
        yes_count = pos["yes_count"] if pos else 0
        no_count = pos["no_count"] if pos else 0
        avg_yes_price = pos["avg_price_cents"] if pos else 0.0
        avg_no_price = pos.get("avg_no_price_cents", 0.0) if pos else 0.0
        realized_pnl = pos["realized_pnl_cents"] if pos else 0

        if signal.action == "buy":
            if signal.side == "yes":
                total_before = yes_count * avg_yes_price
                yes_count += signal.count
                avg_yes_price = (total_before + signal.count * signal.price_cents) / max(yes_count, 1)
            else:
                total_before = no_count * avg_no_price
                no_count += signal.count
                avg_no_price = (total_before + signal.count * signal.price_cents) / max(no_count, 1)
        elif signal.action == "sell":
            if signal.side == "yes":
                yes_count = max(0, yes_count - signal.count)
            else:
                no_count = max(0, no_count - signal.count)

        # Net off paired YES+NO positions — guaranteed $1 payout per pair
        payout_cents = 0
        pairs = min(yes_count, no_count)
        if pairs > 0:
            cost_per_pair = avg_yes_price + avg_no_price
            profit_per_pair = 100 - cost_per_pair  # $1 payout minus cost
            total_profit = int(profit_per_pair * pairs)
            payout_cents = 100 * pairs  # full $1 payout per pair
            realized_pnl += total_profit
            yes_count -= pairs
            no_count -= pairs
            logger.info(
                "NETTED %s: %d pairs @ %.1f+%.1fc = %+dc profit (total realized: %+dc)",
                signal.ticker, pairs, avg_yes_price, avg_no_price, total_profit, realized_pnl,
            )

        await self.db.upsert_position(
            ticker=signal.ticker,
            yes_count=yes_count,
            no_count=no_count,
            avg_price_cents=avg_yes_price,
            avg_no_price_cents=avg_no_price,
            realized_pnl_cents=realized_pnl,
            event_ticker=signal.event_ticker,
            title=signal.title,
        )
        return payout_cents
