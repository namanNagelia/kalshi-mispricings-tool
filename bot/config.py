"""YAML + env var config loader with Pydantic validation."""

import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class RateLimitConfig(BaseModel):
    reads_per_sec: int = 20
    writes_per_sec: int = 10


class ApiConfig(BaseModel):
    private_key_path: str = "../clawdKey.txt"
    api_key_id: str = ""
    base_urls: dict[str, str] = {
        "demo": "https://demo-api.kalshi.co/trade-api/v2",
        "production": "https://api.elections.kalshi.com/trade-api/v2",
    }
    environment: Literal["demo", "production"] = "production"
    rate_limits: RateLimitConfig = RateLimitConfig()

    @property
    def base_url(self) -> str:
        return self.base_urls[self.environment]


class CapitalConfig(BaseModel):
    starting_balance_cents: int = 5000


class RiskConfig(BaseModel):
    max_contracts_per_ticker: int = 10
    max_daily_loss_cents: int = 1000
    min_balance_cents: int = 1000
    max_total_exposure_cents: int = 3000
    profit_target_multiplier: float = 2.0  # sell at 2x buy price


class MarketFilterConfig(BaseModel):
    categories: list[str] = ["Climate and Weather"]
    series_prefixes: list[str] = ["KXHIGH", "KXLOW"]
    min_volume: int = 0  # minimum total volume (contracts) to consider a market
    max_volume: int = 0  # maximum total volume (0 = no cap)
    min_open_interest: int = 0  # minimum open interest to consider


class MarketMakerConfig(BaseModel):
    enabled: bool = True
    scan_interval_sec: int = 10  # check often so we catch fills fast
    min_spread_cents: int = 4
    contracts_per_side: int = 1  # always 1 — inventory kills small accounts
    max_inventory_per_market: int = 4
    max_active_markets: int = 3  # max concurrent markets with positions/pending buys
    buy_timeout_sec: int = 120  # cancel unfilled buy after 2 minutes
    buy_cooldown_sec: int = 600  # skip market for 10 min after canceling a stale buy
    max_days_to_expiry: int = 7  # only trade markets closing within N days (0 = no limit)
    position_ttl_sec: int = 3600  # max hold time before forced exit (profit-taker TTL)


class LadderArbConfig(BaseModel):
    enabled: bool = True
    scan_interval_sec: int = 30
    min_edge_cents: int = 2
    contracts_per_bracket: int = 1
    min_time_to_expiry_hours: int = 2
    max_brackets: int = 8
    min_ask_cents: int = 3  # skip brackets with ask below this (no liquidity)
    partial_max_brackets: int = 3  # max brackets for partial arb (top N by probability)
    categories: list[str] = ["Climate and Weather"]  # only arb these categories


class SpikeFadeConfig(BaseModel):
    enabled: bool = False
    spike_threshold_cents: int = 10
    spike_window_sec: int = 30
    fade_size: int = 2
    stop_loss_cents: int = 5


class StrategiesConfig(BaseModel):
    market_maker: MarketMakerConfig = MarketMakerConfig()
    ladder_arb: LadderArbConfig = LadderArbConfig()
    spike_fade: SpikeFadeConfig = SpikeFadeConfig()


class DashboardConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file: str = "logs/bot.log"


class DatabaseConfig(BaseModel):
    path: str = "kalshi_bot.db"


class BotConfig(BaseModel):
    api: ApiConfig = ApiConfig()
    mode: Literal["paper", "live"] = "paper"
    capital: CapitalConfig = CapitalConfig()
    risk: RiskConfig = RiskConfig()
    market_filters: MarketFilterConfig = MarketFilterConfig()
    strategies: StrategiesConfig = StrategiesConfig()
    dashboard: DashboardConfig = DashboardConfig()
    logging: LoggingConfig = LoggingConfig()
    database: DatabaseConfig = DatabaseConfig()


def load_config(config_path: str = "config.yaml") -> BotConfig:
    """Load config from YAML file and merge env vars."""
    load_dotenv()

    config_file = Path(config_path)
    if config_file.exists():
        with open(config_file) as f:
            raw = yaml.safe_load(f) or {}
    else:
        raw = {}

    config = BotConfig(**raw)

    # Merge API key from env
    api_key_id = os.getenv("KALSHI_API_KEY_ID", "")
    if api_key_id:
        config.api.api_key_id = api_key_id

    # Override mode from env if set
    mode_override = os.getenv("BOT_MODE")
    if mode_override in ("paper", "live"):
        config.mode = mode_override

    return config
