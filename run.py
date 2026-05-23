"""CLI entry point for the Kalshi trading bot."""

import argparse
import asyncio
import sys

import uvicorn

from bot.config import load_config
from bot.client import KalshiClientWrapper
from bot.scheduler import Scheduler
from bot.utils import setup_logging


def parse_args():
    parser = argparse.ArgumentParser(description="Kalshi Trading Bot")
    parser.add_argument(
        "--mode", choices=["paper", "live"], default=None,
        help="Trading mode (default: from config.yaml)"
    )
    parser.add_argument(
        "--config", default="config.yaml",
        help="Path to config file"
    )
    parser.add_argument(
        "--no-dashboard", action="store_true",
        help="Scan and log only, with no web dashboard"
    )
    return parser.parse_args()


async def main():
    args = parse_args()
    config = load_config(args.config)
    if args.mode:
        config.mode = args.mode

    logger = setup_logging(config.logging.level, config.logging.file)
    logger.info("Kalshi bot starting (mode=%s, env=%s)", config.mode, config.api.environment)

    if config.mode == "live":
        if not config.api.api_key_id:
            sys.exit("KALSHI_API_KEY_ID is not set. Create a .env file or set the env var.")
        confirm_live(config)

    scheduler = Scheduler(config, KalshiClientWrapper(config))
    await scheduler.start()
    try:
        if args.no_dashboard:
            await asyncio.Event().wait()  # scan and log until Ctrl-C
        else:
            from dashboard.app import create_app
            server = uvicorn.Server(uvicorn.Config(
                create_app(scheduler),
                host=config.dashboard.host,
                port=config.dashboard.port,
                log_level="warning",
            ))
            logger.info("Dashboard at http://%s:%d", config.dashboard.host, config.dashboard.port)
            await server.serve()  # returns on Ctrl-C
    finally:
        await scheduler.stop()


def confirm_live(config):
    """Make the user type 'yes' before any real order can be placed."""
    risk = config.risk
    print("\n" + "=" * 60)
    print("  LIVE MODE - approved trades place real orders")
    print("=" * 60)
    print(f"  Environment:    {config.api.environment}")
    print(f"  Max at risk:    ${risk.max_total_exposure_cents / 100:.2f}")
    print(f"  Loss limit:     ${risk.max_daily_loss_cents / 100:.2f}")
    print(f"  Cash floor:     ${risk.min_balance_cents / 100:.2f}")
    print(f"  Max per market: {risk.max_contracts_per_ticker} contracts")
    print("=" * 60)
    if input("\nType 'yes' to continue: ").strip().lower() != "yes":
        sys.exit("Aborted.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
