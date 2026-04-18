"""Logging setup and formatting helpers."""

import logging
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

EST = timezone(timedelta(hours=-5))


class ESTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=EST)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


def setup_logging(level: str = "INFO", log_file: str = "logs/bot.log") -> logging.Logger:
    """Configure logging with file + console handlers."""
    logger = logging.getLogger("kalshi_bot")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Avoid duplicate handlers on re-init
    if logger.handlers:
        return logger

    formatter = ESTFormatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    # File handler
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_path)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def attr(obj, key: str, default=""):
    """Get an attribute from an SDK object or dict."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def format_cents(cents: int) -> str:
    """Format cents as dollar string: 5000 -> '$50.00'."""
    return f"${cents / 100:.2f}"


def format_price(price_cents: int) -> str:
    """Format a price in cents: 45 -> '45c'."""
    return f"{price_cents}c"


def calculate_taker_fee(price_cents: int, count: int) -> int:
    """Calculate taker fee in cents. Maker fee is always 0 with post_only.

    Taker fee = 0.07 * P * (1-P) per contract, max 1.75c/contract.
    P is in [0,1] so price_cents/100.
    """
    p = price_cents / 100.0
    fee_per_contract = 0.07 * p * (1 - p) * 100  # back to cents
    fee_per_contract = min(fee_per_contract, 1.75)
    return int(fee_per_contract * count)
