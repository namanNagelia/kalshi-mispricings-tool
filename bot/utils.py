"""Logging setup and formatting helpers."""

import logging
import math
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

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


def parse_time(value) -> Optional[datetime]:
    """Kalshi timestamp ('2026-12-28T04:59:00Z') -> aware datetime, or None."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def format_cents(cents: int) -> str:
    """5000 -> '$50.00'."""
    return f"${cents / 100:.2f}"


def calculate_taker_fee(price_cents: int, count: int) -> int:
    """Taker fee in cents: 7% of price x (1 - price) per contract.

    Kalshi charges fractions of a cent. We round up to a whole cent so an
    edge is never overstated.
    """
    return math.ceil(0.07 * count * price_cents * (100 - price_cents) / 100)
