"""Shared fixtures and builders. No test touches the network."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import BotConfig
from bot.models import Orderbook, OrderbookLevel, Portfolio


@pytest.fixture
def config():
    return BotConfig(mode="paper", api={"environment": "demo", "private_key_path": "/dev/null"})


@pytest.fixture
def client():
    """A Kalshi client whose network calls are mocks."""
    mock = AsyncMock()
    mock.market = MagicMock(return_value=None)
    return mock


def book(ticker="T", bid=None, ask=None, size=10) -> Orderbook:
    """An orderbook with one level each side. `ask` is the YES ask."""
    return Orderbook(
        ticker=ticker,
        yes_bids=[OrderbookLevel(price=bid, quantity=size)] if bid else [],
        no_bids=[OrderbookLevel(price=100 - ask, quantity=size)] if ask else [],
    )


def market(ticker="T", event="E", bid=45, ask=50, volume=1000, days=1, **extra) -> dict:
    """A market as the client returns it after normalizing Kalshi's response."""
    closes = datetime.now(timezone.utc) + timedelta(days=days)
    return {
        "ticker": ticker, "event_ticker": event, "title": f"Title {ticker}", "status": "active",
        "yes_bid": bid, "yes_ask": ask, "volume": volume, "open_interest": 0,
        "close_time": closes.isoformat(),
        "_series_ticker": "SER", "_category": "Climate and Weather", "_event_title": f"Event {event}",
        "_url": "https://kalshi.com/markets/ser", "_mutually_exclusive": True, "_whole_cents": True,
    } | extra


def portfolio(balance=5000, positions=(), orders=()) -> Portfolio:
    return Portfolio(balance_cents=balance, positions=list(positions), orders=list(orders))
