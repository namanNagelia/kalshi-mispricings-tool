"""Shared fixtures: mock client, mock db, sample orderbooks."""

import asyncio
import os
import pytest
import pytest_asyncio

from bot.config import BotConfig, load_config
from bot.db import Database
from bot.models import Orderbook, OrderbookLevel


@pytest.fixture
def config():
    """Create a test config (paper mode, no real API)."""
    return BotConfig(
        mode="paper",
        api={"environment": "demo", "api_key_id": "test-key", "private_key_path": "/dev/null"},
    )


@pytest_asyncio.fixture
async def db(tmp_path):
    """Create a temporary test database."""
    db_path = str(tmp_path / "test.db")
    database = Database(db_path)
    await database.init()
    yield database
    await database.close()


@pytest.fixture
def sample_orderbook_wide():
    """Orderbook with 5c spread: bid=45, ask=50."""
    return Orderbook(
        ticker="TEST-TICKER",
        yes_bids=[OrderbookLevel(price=45, quantity=10)],
        no_bids=[OrderbookLevel(price=50, quantity=10)],  # ask = 100-50 = 50
    )


@pytest.fixture
def sample_orderbook_narrow():
    """Orderbook with 1c spread: bid=49, ask=50."""
    return Orderbook(
        ticker="TEST-TICKER",
        yes_bids=[OrderbookLevel(price=49, quantity=10)],
        no_bids=[OrderbookLevel(price=50, quantity=10)],  # ask = 100-50 = 50
    )


@pytest.fixture
def sample_orderbook_no_spread():
    """Orderbook with no spread (crossed or equal)."""
    return Orderbook(
        ticker="TEST-TICKER",
        yes_bids=[OrderbookLevel(price=50, quantity=10)],
        no_bids=[OrderbookLevel(price=50, quantity=10)],  # ask = 100-50 = 50
    )


@pytest.fixture
def sample_ladder_orderbooks():
    """A set of bracket orderbooks that sum to 92c (arb opportunity after fees).

    Asks: 22 + 32 + 38 = 92, gross edge = 8c.
    Fees: ~1c per bracket = 3c total.
    Net edge = 5c >= min_edge (2c) → arb detected.
    """
    return [
        Orderbook(
            ticker="BRACKET-A",
            yes_bids=[OrderbookLevel(price=20, quantity=5)],
            no_bids=[OrderbookLevel(price=78, quantity=5)],  # ask = 22
        ),
        Orderbook(
            ticker="BRACKET-B",
            yes_bids=[OrderbookLevel(price=30, quantity=5)],
            no_bids=[OrderbookLevel(price=68, quantity=5)],  # ask = 32
        ),
        Orderbook(
            ticker="BRACKET-C",
            yes_bids=[OrderbookLevel(price=15, quantity=5)],
            no_bids=[OrderbookLevel(price=62, quantity=5)],  # ask = 38
        ),
    ]
    # sum of asks = 22 + 32 + 38 = 92 < 100 → buy arb with net edge ~5c after fees


@pytest.fixture
def sample_ladder_no_arb():
    """Bracket orderbooks that sum to 100 (no arb)."""
    return [
        Orderbook(
            ticker="BRACKET-A",
            yes_bids=[OrderbookLevel(price=30, quantity=5)],
            no_bids=[OrderbookLevel(price=67, quantity=5)],  # ask = 33
        ),
        Orderbook(
            ticker="BRACKET-B",
            yes_bids=[OrderbookLevel(price=33, quantity=5)],
            no_bids=[OrderbookLevel(price=66, quantity=5)],  # ask = 34
        ),
        Orderbook(
            ticker="BRACKET-C",
            yes_bids=[OrderbookLevel(price=33, quantity=5)],
            no_bids=[OrderbookLevel(price=67, quantity=5)],  # ask = 33
        ),
    ]
    # sum of asks = 33 + 34 + 33 = 100 → no arb
