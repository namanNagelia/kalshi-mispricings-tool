"""Async orchestrator: strategy loops, reconciliation, PnL snapshots, profit-taking."""

import asyncio
import logging
import signal
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.db import Database
from bot.models import StrategySignal
from bot.order_manager import OrderManager
from bot.risk import RiskManager
from bot.strategies import get_enabled_strategies
from bot.strategies.base import BaseStrategy
from bot.utils import calculate_taker_fee

logger = logging.getLogger("kalshi_bot")


class Scheduler:
    """Orchestrates strategy loops, reconciliation, and PnL tracking."""

    def __init__(self, config: BotConfig, client: KalshiClientWrapper, db: Database):
        self.config = config
        self.client = client
        self.db = db
        self.risk = RiskManager(config, db)
        self.order_manager = OrderManager(config, client, db)
        self.strategies: list[BaseStrategy] = []
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._balance_cents: int = config.capital.starting_balance_cents
        self.manual_tickers: set[str] = set()

    @property
    def trading_active(self) -> bool:
        return self._running

    async def start(self):
        """Initialize and start all loops."""
        logger.info("Starting scheduler (mode=%s, env=%s)", self.config.mode, self.config.api.environment)

        # Initialize strategies
        enabled_classes = get_enabled_strategies(self.config)
        for cls in enabled_classes:
            strategy = cls(self.config, self.client, self.db)
            strategy.order_manager = self.order_manager
            strategy.scheduler = self
            self.strategies.append(strategy)
            logger.info("Loaded strategy: %s (interval=%ds)", strategy.name, strategy.update_interval())

        self._running = True

        # Fetch initial balance in live mode
        if self.config.mode == "live":
            try:
                self._balance_cents = await self.client.get_balance()
                logger.info("Initial balance: %dc", self._balance_cents)
            except Exception as e:
                logger.warning("Failed to fetch initial balance: %s (using config default)", e)

        # Record initial PnL snapshot
        await self.db.insert_pnl_snapshot(
            balance_cents=self._balance_cents,
            equity_cents=self._balance_cents,
        )

        # Start loops
        for strategy in self.strategies:
            task = asyncio.create_task(
                self._strategy_loop(strategy),
                name=f"strategy-{strategy.name}",
            )
            self._tasks.append(task)

        self._tasks.append(asyncio.create_task(
            self._reconciliation_loop(), name="reconciliation"
        ))
        self._tasks.append(asyncio.create_task(
            self._pnl_loop(), name="pnl-snapshot"
        ))
        self._tasks.append(asyncio.create_task(
            self._profit_taking_loop(), name="profit-taker"
        ))

        logger.info("Scheduler started with %d strategies", len(self.strategies))

    async def stop(self):
        """Gracefully shut down: cancel orders, stop loops."""
        if not self._running:
            return
        logger.info("Shutting down scheduler...")
        self._running = False

        # Cancel all resting orders
        try:
            await self.order_manager.cancel_all_orders()
        except Exception as e:
            logger.error("Error canceling orders on shutdown: %s", e)

        # Cleanup strategies
        for strategy in self.strategies:
            try:
                await strategy.cleanup()
            except Exception as e:
                logger.error("Error cleaning up %s: %s", strategy.name, e)

        # Cancel async tasks
        for task in self._tasks:
            task.cancel()

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._tasks.clear()
        self.strategies.clear()
        logger.info("Scheduler stopped")

    async def _strategy_loop(self, strategy: BaseStrategy):
        """Run a single strategy in a loop."""
        while self._running:
            try:
                # Check kill switch
                if await self.risk.is_kill_switch_active():
                    logger.debug("Kill switch active, skipping %s", strategy.name)
                    await asyncio.sleep(strategy.update_interval())
                    continue

                # Reconcile fills before generating signals so positions are up-to-date
                if self.config.mode == "live":
                    try:
                        await self.order_manager.reconcile_fills()
                    except Exception as e:
                        logger.error("Pre-scan fill reconciliation failed: %s", e)

                # Generate signals
                signals = await strategy.generate_signals()

                # Ladder arb needs all-or-nothing execution per event
                if strategy.name == "ladder_arb" and signals:
                    await self._execute_arb_signals(signals)
                else:
                    # Standard signal-by-signal execution
                    for signal in signals:
                        is_valid, reason = await self.risk.validate_signal(signal, self._balance_cents)
                        if not is_valid:
                            logger.info("Signal rejected [%s]: %s", strategy.name, reason)
                            continue

                        order_id, netting_payout = await self.order_manager.submit_order(signal)
                        if order_id and self.config.mode == "paper":
                            self._update_paper_balance(signal, netting_payout)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Strategy %s error: %s", strategy.name, e, exc_info=True)

            await asyncio.sleep(strategy.update_interval())

    async def _execute_arb_signals(self, signals: list[StrategySignal]):
        """Execute arb signals with all-or-nothing semantics per event.

        Groups signals by event_ticker. For each group:
        1. Validate ALL signals against risk limits
        2. Submit ALL signals
        3. If any submission fails in live mode, log warning (partial fill risk)
        """
        arb_groups: dict[str, list[StrategySignal]] = defaultdict(list)
        for signal in signals:
            arb_groups[signal.event_ticker].append(signal)

        for event_ticker, group_signals in arb_groups.items():
            # Validate ALL signals in the group first
            all_valid = True
            for signal in group_signals:
                is_valid, reason = await self.risk.validate_signal(signal, self._balance_cents)
                if not is_valid:
                    logger.info("Arb group %s rejected: %s", event_ticker, reason)
                    all_valid = False
                    break

            if not all_valid:
                continue

            # Submit all signals in the group
            submitted_ids = []
            failed = False
            for signal in group_signals:
                order_id, netting_payout = await self.order_manager.submit_order(signal)
                if order_id:
                    submitted_ids.append(order_id)
                    if self.config.mode == "paper":
                        self._update_paper_balance(signal, netting_payout)
                else:
                    failed = True
                    logger.warning(
                        "Arb leg failed for %s in event %s — partial fill risk!",
                        signal.ticker, event_ticker,
                    )
                    break

            if failed and submitted_ids:
                logger.warning(
                    "Arb group %s: %d/%d legs filled before failure. "
                    "Manual review needed for partial arb position.",
                    event_ticker, len(submitted_ids), len(group_signals),
                )

    def _update_paper_balance(self, signal: StrategySignal, netting_payout: int):
        """Update in-memory paper balance after a fill."""
        cost = signal.price_cents * signal.count
        fee = 0
        if not signal.post_only:
            fee = calculate_taker_fee(signal.price_cents, signal.count)

        if signal.action == "buy":
            self._balance_cents -= cost + fee
        else:
            self._balance_cents += cost - fee

        # Credit netting payout ($1 per netted pair)
        if netting_payout > 0:
            self._balance_cents += netting_payout

    async def _profit_taking_loop(self):
        """Check positions for profit targets and TTL-based exits every 30 seconds."""
        multiplier = self.config.risk.profit_target_multiplier
        ttl_sec = self.config.strategies.market_maker.position_ttl_sec
        logger.info("Profit-taker running (target: %.1fx, TTL: %ds)", multiplier, ttl_sec)

        while self._running:
            try:
                if await self.risk.is_kill_switch_active():
                    await asyncio.sleep(30)
                    continue

                now = datetime.now(timezone.utc)
                positions = await self.db.get_all_positions()
                for pos in positions:
                    ticker = pos["ticker"]
                    yes_count = pos["yes_count"]
                    no_count = pos["no_count"]
                    avg_price = pos["avg_price_cents"]

                    if yes_count <= 0 and no_count <= 0:
                        continue
                    if avg_price <= 0:
                        continue

                    # Check position TTL — force exit stale positions
                    opened_at_str = pos.get("opened_at", "")
                    position_expired = False
                    if opened_at_str:
                        try:
                            opened_at = datetime.strptime(opened_at_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                            age_sec = (now - opened_at).total_seconds()
                            if age_sec > ttl_sec:
                                position_expired = True
                        except (ValueError, TypeError):
                            pass

                    # Fetch current orderbook to see if we can sell at target
                    try:
                        ob = await self.client.get_market_orderbook(ticker)
                    except Exception as e:
                        logger.debug("Profit-taker: can't fetch OB for %s: %s", ticker, e)
                        continue

                    # For YES positions: sell YES when current best bid >= 2x avg cost OR TTL expired
                    if yes_count > 0 and ob.best_yes_bid is not None:
                        target_price = int(avg_price * multiplier)
                        target_price = min(target_price, 99)

                        should_sell = ob.best_yes_bid >= target_price
                        exit_reason = f"PROFIT TAKE: bought@{avg_price:.0f}c, selling@{ob.best_yes_bid}c ({multiplier:.1f}x)"

                        if not should_sell and position_expired:
                            should_sell = True
                            exit_reason = f"TTL EXIT: bought@{avg_price:.0f}c, held>{ttl_sec}s, exit@{ob.best_yes_bid}c"

                        if should_sell:
                            sell_price = ob.best_yes_bid
                            no_price = 100 - sell_price
                            if 1 <= no_price <= 99:
                                sig = StrategySignal(
                                    strategy="profit_taker",
                                    ticker=ticker,
                                    side="no",
                                    action="buy",
                                    price_cents=no_price,
                                    count=yes_count,
                                    reason=exit_reason,
                                    post_only=True,
                                )
                                is_valid, reason = await self.risk.validate_signal(sig, self._balance_cents)
                                if not is_valid:
                                    logger.info("Profit-taker signal rejected for %s: %s", ticker, reason)
                                    continue
                                order_id, _ = await self.order_manager.submit_order(sig)
                                if order_id:
                                    profit = (sell_price - avg_price) * yes_count
                                    logger.info(
                                        "%s on %s: %d YES sold @%dc (cost %dc) = %+dc",
                                        "TTL EXIT" if position_expired else "PROFIT TAKEN",
                                        ticker, yes_count, sell_price, int(avg_price), int(profit),
                                    )
                                    if self.config.mode == "paper":
                                        self._balance_cents += sell_price * yes_count
                        else:
                            logger.debug(
                                "  %s: hold YES x%d (avg=%dc, target=%dc, bid=%dc)",
                                ticker, yes_count, int(avg_price), target_price, ob.best_yes_bid,
                            )

                    # For NO positions: sell NO when current best no bid >= target OR TTL expired
                    if no_count > 0 and ob.no_bids:
                        best_no_bid = max(l.price for l in ob.no_bids)
                        no_avg = pos.get("avg_no_price_cents", 0.0)
                        if no_avg <= 0:
                            no_avg = 100 - avg_price if avg_price > 0 else 0
                        target_no = int(no_avg * multiplier)
                        target_no = min(target_no, 99)

                        should_sell = best_no_bid >= target_no and no_avg > 0
                        exit_reason = f"PROFIT TAKE NO: cost@{no_avg:.0f}c, selling@{best_no_bid}c ({multiplier:.1f}x)"

                        if not should_sell and position_expired and no_avg > 0:
                            should_sell = True
                            exit_reason = f"TTL EXIT NO: cost@{no_avg:.0f}c, held>{ttl_sec}s, exit@{best_no_bid}c"

                        if should_sell:
                            sig = StrategySignal(
                                strategy="profit_taker",
                                ticker=ticker,
                                side="yes",
                                action="buy",
                                price_cents=100 - best_no_bid,
                                count=no_count,
                                reason=exit_reason,
                                post_only=True,
                            )
                            is_valid, reason = await self.risk.validate_signal(sig, self._balance_cents)
                            if not is_valid:
                                logger.info("Profit-taker signal rejected for %s: %s", ticker, reason)
                                continue
                            order_id, _ = await self.order_manager.submit_order(sig)
                            if order_id:
                                logger.info(
                                    "%s on %s: %d NO sold @%dc",
                                    "TTL EXIT" if position_expired else "PROFIT TAKEN",
                                    ticker, no_count, best_no_bid,
                                )
                                if self.config.mode == "paper":
                                    self._balance_cents += best_no_bid * no_count

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Profit-taker error: %s", e, exc_info=True)

            await asyncio.sleep(30)

    async def _reconciliation_loop(self):
        """Reconcile fills first (so we know which orders filled), then orders."""
        while self._running:
            try:
                # Fills first — so reconcile_orders can check if an order has fills
                await self.order_manager.reconcile_fills()
                await self.order_manager.reconcile_orders()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Reconciliation error: %s", e)
            await asyncio.sleep(10)  # match strategy scan interval for fast sell placement

    async def _pnl_loop(self):
        """Take PnL snapshots every 5 minutes."""
        while self._running:
            try:
                # Fetch live balance if in live mode
                if self.config.mode == "live":
                    try:
                        self._balance_cents = await self.client.get_balance()
                    except Exception as e:
                        logger.warning("Balance fetch failed: %s", e)

                # Realized PnL = actual profit from completed trades (netting)
                realized_pnl = await self.db.get_total_realized_pnl()
                exposure = await self.db.get_total_exposure_cents()
                equity = self._balance_cents + exposure  # cash + locked-in orders

                await self.db.insert_pnl_snapshot(
                    balance_cents=self._balance_cents,
                    equity_cents=equity,
                    realized_pnl_cents=realized_pnl,
                    daily_pnl_cents=realized_pnl,  # daily = realized (hard cash)
                )

                # Check daily loss limit
                if realized_pnl < -self.config.risk.max_daily_loss_cents:
                    await self.risk.activate_kill_switch(
                        f"Daily loss limit exceeded: {realized_pnl}c"
                    )
                    await self.order_manager.cancel_all_orders()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("PnL snapshot error: %s", e)

            await asyncio.sleep(300)  # 5 minutes

    @property
    def balance_cents(self) -> int:
        return self._balance_cents
