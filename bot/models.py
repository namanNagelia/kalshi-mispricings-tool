"""Data shapes shared across the bot. All prices are whole cents."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel


class OrderbookLevel(BaseModel):
    price: int
    quantity: int


class Orderbook(BaseModel):
    """Resting bids on each side. Kalshi has no asks: a YES ask is a NO bid."""

    ticker: str
    yes_bids: list[OrderbookLevel] = []
    no_bids: list[OrderbookLevel] = []

    @property
    def best_yes_bid(self) -> Optional[int]:
        return max((level.price for level in self.yes_bids), default=None)

    @property
    def best_yes_ask(self) -> Optional[int]:
        best_no_bid = max((level.price for level in self.no_bids), default=None)
        return None if best_no_bid is None else 100 - best_no_bid

    @property
    def bid_size(self) -> int:
        """Contracts resting at the best YES bid."""
        return sum(l.quantity for l in self.yes_bids if l.price == self.best_yes_bid)

    @property
    def ask_size(self) -> int:
        """Contracts offered at the best YES ask."""
        return sum(l.quantity for l in self.no_bids if 100 - l.price == self.best_yes_ask)

    @property
    def spread(self) -> Optional[int]:
        if self.best_yes_bid is None or self.best_yes_ask is None:
            return None
        return self.best_yes_ask - self.best_yes_bid


class StrategySignal(BaseModel):
    """One order a strategy wants to place."""

    strategy: str
    ticker: str
    side: Literal["yes", "no"]
    action: Literal["buy", "sell"] = "buy"
    price_cents: int
    count: int = 1
    post_only: bool = True
    title: str = ""

    @property
    def cost_cents(self) -> int:
        return self.price_cents * self.count


class Opportunity(BaseModel):
    """Something a strategy found. Nothing is traded until it is approved."""

    id: str  # stable between scans, so a skipped one stays skipped
    strategy: str
    kind: Literal["spread", "ladder_buy", "ladder_sell"]
    title: str
    url: str
    edge_cents: int
    closes_at: Optional[datetime] = None
    numbers: dict[str, int] = {}  # what the dashboard draws: bid/ask, or total/fees
    legs: list[StrategySignal]


class Position(BaseModel):
    ticker: str
    side: Literal["yes", "no"]
    count: int
    cost_cents: int
    realized_pnl_cents: int = 0


class RestingOrder(BaseModel):
    order_id: str
    ticker: str
    side: Literal["yes", "no"]
    price_cents: int
    remaining: int
    created_at: datetime

    @property
    def cost_cents(self) -> int:
        return self.price_cents * self.remaining


class Portfolio(BaseModel):
    """The account as Kalshi reports it. This is the bot's only record of trades."""

    balance_cents: int
    positions: list[Position] = []
    orders: list[RestingOrder] = []

    @property
    def exposure_cents(self) -> int:
        """Money at risk: what open positions cost plus what resting orders would cost."""
        return sum(p.cost_cents for p in self.positions) + sum(o.cost_cents for o in self.orders)

    @property
    def equity_cents(self) -> int:
        """Cash plus positions at cost. It only moves when a profit or loss is realized."""
        return self.balance_cents + self.exposure_cents

    def position(self, ticker: str) -> Optional[Position]:
        return next((p for p in self.positions if p.ticker == ticker), None)

    def orders_for(self, ticker: str) -> list[RestingOrder]:
        return [o for o in self.orders if o.ticker == ticker]
