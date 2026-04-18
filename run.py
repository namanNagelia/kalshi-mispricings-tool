"""CLI entry point for the Kalshi trading bot."""

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading

import uvicorn

from bot.config import load_config
from bot.client import KalshiClientWrapper
from bot.db import Database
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
        help="Disable the web dashboard"
    )
    return parser.parse_args()


async def main():
    args = parse_args()

    # Load config
    config = load_config(args.config)
    if args.mode:
        config.mode = args.mode

    # ── Strategy selection ────────────────────────────────────────
    strategies = {
        "1": ("Market Maker", "market_maker"),
        # "2": ("Ladder Arb", "ladder_arb"),   # uncomment when ready
        # "3": ("Spike Fade", "spike_fade"),    # uncomment when ready
    }

    print("\n  Select strategy:")
    for key, (label, _) in strategies.items():
        print(f"    {key}) {label}")

    choice = input("\n  Enter choice: ").strip()
    if choice not in strategies:
        print("Invalid choice. Exiting.")
        sys.exit(1)

    selected_label, selected_key = strategies[choice]
    print(f"  → {selected_label}\n")

    # Disable everything, then enable only the chosen strategy
    config.strategies.market_maker.enabled = False
    config.strategies.ladder_arb.enabled = False
    config.strategies.spike_fade.enabled = False
    setattr(getattr(config.strategies, selected_key), "enabled", True)

    # Setup logging
    logger = setup_logging(config.logging.level, config.logging.file)
    logger.info("=" * 60)
    logger.info("Kalshi Trading Bot starting")
    logger.info("Mode: %s | Environment: %s", config.mode, config.api.environment)
    logger.info("=" * 60)

    if config.mode == "live" and not config.api.api_key_id:
        logger.error("KALSHI_API_KEY_ID not set. Create a .env file or set the env var.")
        sys.exit(1)

    # Safety confirmation for live mode
    if config.mode == "live":
        risk = config.risk
        print("\n" + "=" * 60)
        print("  LIVE TRADING MODE - REAL MONEY")
        print("=" * 60)
        print(f"  Environment:    {config.api.environment}")
        print(f"  Max exposure:   ${risk.max_total_exposure_cents / 100:.2f}")
        print(f"  Daily loss cap: ${risk.max_daily_loss_cents / 100:.2f}")
        print(f"  Min balance:    ${risk.min_balance_cents / 100:.2f}")
        print(f"  Max per ticker: {risk.max_contracts_per_ticker} contracts")
        print(f"  Strategy:       {selected_label}")
        print("=" * 60)
        confirm = input("\nType 'yes' to start live trading: ").strip().lower()
        if confirm != "yes":
            print("Aborted.")
            sys.exit(0)
        print()

    # Initialize components
    db = Database(config.database.path)
    await db.init()

    client = KalshiClientWrapper(config)
    scheduler = Scheduler(config, client, db)

    # Handle SIGINT
    loop = asyncio.get_event_loop()
    shutdown_event = asyncio.Event()

    def handle_signal():
        logger.info("Received shutdown signal")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle_signal)

    # Start dashboard in background thread
    dashboard_thread = None
    if not args.no_dashboard:
        from dashboard.app import create_app
        app = create_app(scheduler=scheduler, db=db, config=config, main_loop=loop)

        uvicorn_config = uvicorn.Config(
            app,
            host=config.dashboard.host,
            port=config.dashboard.port,
            log_level="warning",
        )
        server = uvicorn.Server(uvicorn_config)

        dashboard_thread = threading.Thread(target=server.run, daemon=True)
        dashboard_thread.start()
        logger.info(
            "Dashboard running at http://%s:%d — click Start Trading to begin",
            config.dashboard.host, config.dashboard.port,
        )

    # Wait for shutdown signal (trading is started/stopped from dashboard UI)
    await shutdown_event.wait()

    # Graceful shutdown
    logger.info("Initiating graceful shutdown...")
    if scheduler.trading_active:
        await scheduler.stop()

    await db.close()
    logger.info("Bot stopped cleanly")


if __name__ == "__main__":
    asyncio.run(main())
