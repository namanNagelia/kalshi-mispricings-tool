"""What every strategy provides: a scan that finds opportunities, never trades."""

import abc
from typing import Optional

from bot.client import KalshiClientWrapper
from bot.config import BotConfig
from bot.models import Opportunity


class BaseStrategy(abc.ABC):
    name: str = "base"
    label: str = "Base"

    def __init__(self, config: BotConfig, client: KalshiClientWrapper):
        self.config = config
        self.client = client
        self.last_scan = "First scan in progress"  # one line for the dashboard
        self.near_misses: list[dict] = []  # closest things that did not qualify, to show anyway

    @abc.abstractmethod
    async def scan(self) -> list[Opportunity]:
        """Look across Kalshi and return what is worth showing."""

    @abc.abstractmethod
    async def refresh(self, opportunity: Opportunity) -> Optional[Opportunity]:
        """Re-price an opportunity just before trading it. None if it has gone."""

    @abc.abstractmethod
    def update_interval(self) -> int:
        """Seconds between scans."""
