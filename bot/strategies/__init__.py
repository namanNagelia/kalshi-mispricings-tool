"""Strategy registry."""

from bot.strategies.base import BaseStrategy
from bot.strategies.ladder_arb import LadderArbStrategy
from bot.strategies.market_maker import MarketMakerStrategy


def get_enabled_strategies(config) -> list[type[BaseStrategy]]:
    """Strategy classes that are switched on in the config."""
    enabled = []
    if config.strategies.market_maker.enabled:
        enabled.append(MarketMakerStrategy)
    if config.strategies.ladder_arb.enabled:
        enabled.append(LadderArbStrategy)
    return enabled
