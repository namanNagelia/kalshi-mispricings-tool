"""Strategy registry."""

from bot.strategies.base import BaseStrategy
from bot.strategies.ladder_arb import LadderArbStrategy
from bot.strategies.market_maker import MarketMakerStrategy
from bot.strategies.spike_fade import SpikeFadeStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    "market_maker": MarketMakerStrategy,
    "ladder_arb": LadderArbStrategy,
    "spike_fade": SpikeFadeStrategy,
}


def get_enabled_strategies(config) -> list[type[BaseStrategy]]:
    """Return strategy classes that are enabled in config."""
    enabled = []
    strat_cfg = config.strategies
    if strat_cfg.market_maker.enabled:
        enabled.append(MarketMakerStrategy)
    if strat_cfg.ladder_arb.enabled:
        enabled.append(LadderArbStrategy)
    if strat_cfg.spike_fade.enabled:
        enabled.append(SpikeFadeStrategy)
    return enabled
