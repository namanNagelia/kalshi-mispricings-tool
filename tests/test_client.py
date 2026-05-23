"""The translation between the bot's units and Kalshi's wire format."""

import pytest

from bot.client import KalshiClientWrapper, to_cents, to_count
from bot.utils import calculate_taker_fee


def test_fixed_point_conversion():
    assert to_cents("0.5600") == 56
    assert to_cents(None) == 0
    assert to_count("10.00") == 10
    assert to_count("0.50") == 0  # fractional contracts round down


def test_taker_fee_rounds_up():
    assert calculate_taker_fee(50, 1) == 2   # 1.75c
    assert calculate_taker_fee(10, 1) == 1   # 0.63c
    assert calculate_taker_fee(50, 10) == 18  # 17.5c


@pytest.fixture
def sent(config):
    """A client that records order bodies and never touches the network."""
    client = KalshiClientWrapper(config)
    bodies = []

    async def fake_request(method, path, params=None, body=None):
        bodies.append(body)
        return {"order_id": "abc", "fill_count": "0.00", "remaining_count": "1.00"}

    client._request = fake_request
    client.bodies = bodies
    return client


@pytest.mark.asyncio
async def test_buy_yes_is_a_resting_bid(sent):
    result = await sent.create_order("T", "buy", "yes", 1, 45)
    body = sent.bodies[0]
    assert (body["side"], body["price"], body["count"]) == ("bid", "0.4500", "1.00")
    assert body["post_only"] and body["time_in_force"] == "good_till_canceled"
    assert result == {"order_id": "abc", "filled": 0, "remaining": 1}


@pytest.mark.asyncio
async def test_buy_no_is_an_ask_at_the_yes_price(sent):
    await sent.create_order("T", "buy", "no", 2, 30, post_only=False)
    body = sent.bodies[0]
    assert (body["side"], body["price"], body["count"]) == ("ask", "0.7000", "2.00")
    assert not body["post_only"] and body["time_in_force"] == "immediate_or_cancel"
