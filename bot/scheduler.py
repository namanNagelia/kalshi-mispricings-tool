"""The bot's main loop: scan for opportunities, wait for approval, then trade.

Strategies only ever propose. An order is sent when an opportunity is approved
from the dashboard, with one exception: after an approved market-maker bid
fills, the bot quotes the exit itself.

Nothing is stored locally. Positions and orders are read from Kalshi.
"""

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.models import Opportunity, Portfolio, StrategySignal
from bot.risk import RiskManager
from bot.strategies import get_enabled_strategies
from bot.strategies.market_maker import MarketMakerStrategy
from bot.utils import format_cents

logger = logging.getLogger("kalshi_bot")

PORTFOLIO_REFRESH_SEC = 5
# A new order can take a moment to show up in Kalshi's order list.
SETTLE_SEC = 30


class Scheduler:
    def __init__(self, config: BotConfig, client: KalshiClientWrapper):
        self.config = config
        self.client = client
        self.live = config.mode == "live"
        self.has_account = bool(config.api.api_key_id)
        self.risk = RiskManager(config)
        self.strategies = [cls(config, client) for cls in get_enabled_strategies(config)]

        self.opportunities: dict[str, Opportunity] = {}
        self.portfolio = Portfolio(balance_cents=config.capital.starting_balance_cents)
        self.activity: deque[dict] = deque(maxlen=100)

        self._skipped: set[str] = set()
        self._managed: dict[str, float] = {}  # market-maker ticker -> when its bid was placed
        self._start_equity: Optional[int] = None
        self._account_error = ""
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle ---

    async def start(self):
        logger.info("Starting (mode=%s, env=%s)", self.config.mode, self.config.api.environment)
        for strategy in self.strategies:
            self._tasks.append(asyncio.create_task(self._scan_loop(strategy)))
        if self.has_account:
            self._tasks.append(asyncio.create_task(self._account_loop()))

    async def stop(self):
        """Stop the loops. Resting orders are left on Kalshi; cancel them from the dashboard."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("Stopped")

    # --- loops ---

    async def _scan_loop(self, strategy):
        while True:
            try:
                found = await strategy.scan()
                held = {p.ticker for p in self.portfolio.positions} | {o.ticker for o in self.portfolio.orders}
                fresh = {
                    o.id: o for o in found
                    if o.id not in self._skipped and not held & {leg.ticker for leg in o.legs}
                }
                others = {k: o for k, o in self.opportunities.items() if o.strategy != strategy.name}
                self.opportunities = others | fresh
                logger.info("%s: %s", strategy.label, strategy.last_scan)
            except Exception as e:
                strategy.last_scan = f"Scan failed: {e}"
                logger.error("%s scan failed: %s", strategy.name, e, exc_info=True)
            await asyncio.sleep(strategy.update_interval())

    async def _account_loop(self):
        """Keep the portfolio current, enforce the loss limit, manage approved bids."""
        while True:
            try:
                await self._refresh_portfolio()
                if self.live:
                    await self._manage_market_maker()
            except Exception as e:
                self._account_error = str(e)
                logger.error("Account refresh failed: %s", e)
            await asyncio.sleep(PORTFOLIO_REFRESH_SEC)

    async def _refresh_portfolio(self):
        self.portfolio = await self.client.get_portfolio()
        self._account_error = ""
        if self._start_equity is None:
            self._start_equity = self.portfolio.equity_cents
            self.risk.exposure_at_start_cents = self.portfolio.exposure_cents

        was_paused = self.risk.paused
        self.risk.check_loss(self._start_equity, self.portfolio)
        if self.risk.paused and not was_paused:
            self._note(f"Paused trading: {self.risk.paused_because}", "warn")

    async def _manage_market_maker(self):
        """Quote the exit once an approved bid fills; cancel bids that sat too long."""
        maker = next((s for s in self.strategies if isinstance(s, MarketMakerStrategy)), None)
        timeout = self.config.strategies.market_maker.buy_timeout_sec
        now = datetime.now(timezone.utc)

        for ticker, placed_at in list(self._managed.items()):
            position = self.portfolio.position(ticker)
            orders = self.portfolio.orders_for(ticker)
            bids = [o for o in orders if o.side == "yes"]
            exits = [o for o in orders if o.side == "no"]

            for order in bids:
                if (now - order.created_at).total_seconds() > timeout:
                    await self.client.cancel_order(order.order_id, ticker)
                    self._note(f"Cancelled bid on {ticker}: unfilled after {timeout}s")

            if position and position.side == "yes" and not exits and not self.risk.paused:
                book = await self.client.get_market_orderbook(ticker)
                await self._place(maker.exit_quote(position, book))

            if not position and not orders and time.monotonic() - placed_at > SETTLE_SEC:
                del self._managed[ticker]

    # --- actions from the dashboard ---

    async def trade(self, opportunity_id: str) -> str:
        """Approve an opportunity: re-price it, check risk, place its orders."""
        opportunity = self.opportunities.pop(opportunity_id, None)
        if opportunity is None:
            return self._note("That opportunity is no longer on the list", "warn")

        strategy = next(s for s in self.strategies if s.name == opportunity.strategy)
        try:
            opportunity = await strategy.refresh(opportunity)
        except Exception as e:
            return self._note(f"Not placed: could not re-check prices ({e})", "warn")
        if opportunity is None:
            return self._note("Not placed: prices moved and the opportunity is gone", "warn")

        if self.has_account:
            await self._refresh_portfolio()
        refusal = self.risk.check(opportunity.legs, self.portfolio)
        if refusal:
            return self._note(f"Not placed: {refusal}", "warn")

        done = 0
        for leg in opportunity.legs:
            if not await self._place(leg):
                break
            done += 1

        if done < len(opportunity.legs) and len(opportunity.legs) > 1:
            return self._note(
                f"Only {done} of {len(opportunity.legs)} legs filled on {opportunity.title}. "
                "The set is incomplete: review it on Kalshi.", "bad",
            )
        if done and opportunity.kind == "spread" and self.live:
            self._managed[opportunity.legs[0].ticker] = time.monotonic()
        return self.activity[0]["text"]  # the outcome of the last order sent

    def skip(self, opportunity_id: str):
        """Hide an opportunity until the bot restarts."""
        self._skipped.add(opportunity_id)
        self.opportunities.pop(opportunity_id, None)

    async def cancel_order(self, order_id: str) -> str:
        order = next((o for o in self.portfolio.orders if o.order_id == order_id), None)
        if order is None:
            return self._note("That order is no longer resting", "warn")
        await self.client.cancel_order(order.order_id, order.ticker)
        self._managed.pop(order.ticker, None)
        await self._refresh_portfolio()
        return self._note(f"Cancelled order on {order.ticker}")

    async def pause(self) -> str:
        """Stop placing orders and cancel every order resting on the account."""
        self.risk.pause("paused from the dashboard")
        self._managed.clear()
        for order in self.portfolio.orders:
            try:
                await self.client.cancel_order(order.order_id, order.ticker)
            except Exception as e:
                self._note(f"Could not cancel order on {order.ticker}: {e}", "bad")
        if self.has_account:
            await self._refresh_portfolio()
        return self._note("Paused trading and cancelled all resting orders", "warn")

    def resume(self) -> str:
        self.risk.resume()
        return self._note("Resumed trading")

    # --- helpers ---

    async def _place(self, signal: StrategySignal) -> bool:
        """Send one order. True if it is resting or filled in full."""
        what = f"{signal.count} {signal.side.upper()} at {signal.price_cents}c on {signal.ticker}"
        if not self.live:
            self._note(f"Dry run, nothing sent: buy {what}")
            return True
        try:
            result = await self.client.create_order(
                ticker=signal.ticker,
                action=signal.action,
                side=signal.side,
                count=signal.count,
                price_cents=signal.price_cents,
                post_only=signal.post_only,
            )
        except Exception as e:
            self._note(f"Kalshi rejected buy {what}: {e}", "bad")
            return False

        if result["remaining"]:
            self._note(f"Resting: buy {what}")
            return True
        if result["filled"] == signal.count:
            self._note(f"Filled: bought {what}", "good")
            return True
        self._note(f"Filled {result['filled']} of {signal.count}: buy {what}", "bad")
        return False

    def _note(self, text: str, level: str = "info") -> str:
        """Record something for the dashboard's activity list."""
        self.activity.appendleft({"time": datetime.now(timezone.utc).isoformat(), "level": level, "text": text})
        logger.info(text)
        return text

    def state(self) -> dict:
        """Everything the dashboard shows, in one snapshot."""
        def describe(ticker: str) -> dict:
            market = self.client.market(ticker) or {}
            title, outcome = market.get("title", ""), market.get("yes_sub_title", "")
            if outcome and outcome.lower() not in title.lower():
                title = f"{title} ({outcome})"  # "Who will win?" says nothing without the name
            return {"title": title, "url": market.get("_url", "https://kalshi.com/portfolio")}

        def position_row(position) -> dict:
            """A position with what it would fetch if sold into the best bid right now."""
            market = self.client.market(position.ticker)
            row = position.model_dump() | describe(position.ticker) | {"price_cents": None, "profit_cents": None}
            if market:
                # Selling NO means hitting the YES ask from the other side.
                if position.side == "yes":
                    price = market["yes_bid"]
                else:
                    price = 100 - market["yes_ask"] if market["yes_ask"] else 0
                row["price_cents"] = price
                row["profit_cents"] = price * position.count - position.cost_cents
            return row

        positions = [position_row(p) for p in self.portfolio.positions]
        limits = self.config.risk
        return {
            "live": self.live,
            "environment": self.config.api.environment,
            "has_account": self.has_account,
            "account_error": self._account_error,
            "paused_because": self.risk.paused_because,
            "balance_cents": self.portfolio.balance_cents,
            "exposure_cents": self.risk.added_exposure_cents(self.portfolio),
            "exposure_limit_cents": limits.max_total_exposure_cents,
            "session_pnl_cents": self.portfolio.equity_cents - (self._start_equity or self.portfolio.equity_cents),
            "loss_limit_cents": limits.max_daily_loss_cents,
            "open_profit_cents": sum(p["profit_cents"] or 0 for p in positions),
            "scans": [
                {"strategy": s.name, "label": s.label, "summary": s.last_scan, "near_misses": s.near_misses}
                for s in self.strategies
            ],
            "opportunities": sorted(
                (o.model_dump(mode="json") for o in self.opportunities.values()),
                key=lambda o: o["edge_cents"], reverse=True,
            ),
            "positions": positions,
            "orders": [
                o.model_dump(mode="json") | describe(o.ticker) | {"managed": o.ticker in self._managed}
                for o in self.portfolio.orders
            ],
            "activity": list(self.activity),
        }
