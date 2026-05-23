"""Risk limits against a portfolio."""

from datetime import datetime, timezone

import pytest

from bot.models import Position, RestingOrder, StrategySignal
from bot.risk import RiskManager
from tests.conftest import portfolio


@pytest.fixture
def risk(config):
    config.risk.max_contracts_per_ticker = 2
    config.risk.max_total_exposure_cents = 400
    config.risk.min_balance_cents = 100
    config.risk.max_daily_loss_cents = 200
    return RiskManager(config)


def buy(ticker="T", side="yes", price=45, count=1):
    return StrategySignal(strategy="test", ticker=ticker, side=side, price_cents=price, count=count)


def test_allows_an_order_within_limits(risk):
    assert risk.check([buy()], portfolio()) is None


def test_refuses_everything_while_paused(risk):
    risk.pause("testing")
    assert "paused" in risk.check([buy()], portfolio())
    risk.resume()
    assert risk.check([buy()], portfolio()) is None


def test_counts_positions_and_resting_orders_toward_the_market_limit(risk):
    held = Position(ticker="T", side="yes", count=1, cost_cents=45)
    resting = RestingOrder(order_id="o", ticker="T", side="yes", price_cents=45, remaining=1,
                           created_at=datetime.now(timezone.utc))
    assert "per market" in risk.check([buy()], portfolio(positions=[held], orders=[resting]))


def test_closing_a_position_is_always_allowed(risk):
    held = Position(ticker="T", side="yes", count=2, cost_cents=390)
    assert risk.check([buy(side="no", price=60, count=2)], portfolio(balance=150, positions=[held])) is None


def test_exposure_limit_covers_the_whole_group(risk):
    legs = [buy("A", price=90), buy("B", price=90), buy("C", price=90), buy("D", price=90), buy("E", price=90)]
    assert "at risk" in risk.check(legs, portfolio())


def test_holdings_from_before_the_bot_started_do_not_count(risk):
    old_holding = Position(ticker="OLD", side="yes", count=30, cost_cents=2000)
    risk.exposure_at_start_cents = 2000
    assert risk.check([buy()], portfolio(positions=[old_holding])) is None


def test_keeps_the_cash_floor(risk):
    assert "cash floor" in risk.check([buy(price=60)], portfolio(balance=150))


def test_rejects_a_price_outside_the_book(risk):
    assert "Bad order" in risk.check([buy(price=100)], portfolio())


def test_loss_limit_pauses_trading(risk):
    risk.check_loss(5000, portfolio(balance=4900))
    assert not risk.paused
    risk.check_loss(5000, portfolio(balance=4700))
    assert risk.paused
