"""REST endpoints + SSE stream for the dashboard."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse

logger = logging.getLogger("kalshi_bot")

# Global references set by create_router
_scheduler = None
_db = None
_config = None
_main_loop = None  # main asyncio event loop (for cross-thread dispatch)


def create_router(scheduler=None, db=None, config=None, main_loop=None) -> APIRouter:
    global _scheduler, _db, _config, _main_loop
    _scheduler = scheduler
    _db = db
    _config = config
    _main_loop = main_loop

    return router


router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def index():
    """Serve the dashboard HTML."""
    html_path = Path(__file__).parent / "static" / "index.html"
    return HTMLResponse(html_path.read_text())


@router.get("/api/status")
async def get_status():
    """Get bot status: mode, kill switch, balance, strategies, trading state."""
    kill_switch = await _db.is_kill_switch_active() if _db else False
    balance = _scheduler.balance_cents if _scheduler else 0
    strategies = []
    if _scheduler:
        for s in _scheduler.strategies:
            strategies.append({
                "name": s.name,
                "interval": s.update_interval(),
            })

    return {
        "mode": _config.mode if _config else "unknown",
        "environment": _config.api.environment if _config else "unknown",
        "kill_switch": kill_switch,
        "balance_cents": balance,
        "strategies": strategies,
        "trading_active": _scheduler.trading_active if _scheduler else False,
    }


# ── Trading Start/Stop ──────────────────────────────────────


@router.post("/api/trading/start")
async def start_trading():
    if not _scheduler or not _main_loop:
        return JSONResponse({"error": "Scheduler not available"}, status_code=500)
    if _scheduler.trading_active:
        return {"status": "already_running"}

    future = asyncio.run_coroutine_threadsafe(_scheduler.start(), _main_loop)
    future.result(timeout=10)
    return {"status": "started"}


@router.post("/api/trading/stop")
async def stop_trading():
    if not _scheduler or not _main_loop:
        return JSONResponse({"error": "Scheduler not available"}, status_code=500)
    if not _scheduler.trading_active:
        return {"status": "already_stopped"}

    future = asyncio.run_coroutine_threadsafe(_scheduler.stop(), _main_loop)
    future.result(timeout=30)
    return {"status": "stopped"}


# ── Manual Tickers ───────────────────────────────────────────


@router.get("/api/manual_tickers")
async def get_manual_tickers():
    if not _scheduler:
        return []
    return sorted(_scheduler.manual_tickers)


@router.post("/api/manual_tickers")
async def add_manual_ticker(request: Request):
    if not _scheduler:
        return JSONResponse({"error": "Scheduler not available"}, status_code=500)
    body = await request.json()
    ticker = body.get("ticker", "").strip().upper()
    if not ticker:
        return JSONResponse({"error": "ticker is required"}, status_code=400)
    _scheduler.manual_tickers.add(ticker)
    logger.info("Manual ticker added: %s", ticker)
    return {"status": "added", "ticker": ticker, "tickers": sorted(_scheduler.manual_tickers)}


@router.delete("/api/manual_tickers/{ticker}")
async def remove_manual_ticker(ticker: str):
    if not _scheduler:
        return JSONResponse({"error": "Scheduler not available"}, status_code=500)
    _scheduler.manual_tickers.discard(ticker.upper())
    logger.info("Manual ticker removed: %s", ticker)
    return {"status": "removed", "ticker": ticker, "tickers": sorted(_scheduler.manual_tickers)}


# ── Existing Endpoints ───────────────────────────────────────


@router.get("/api/positions")
async def get_positions():
    if not _db:
        return []
    return await _db.get_all_positions()


@router.get("/api/orders")
async def get_orders(limit: int = 50):
    if not _db:
        return []
    return await _db.get_orders(limit=limit)


@router.get("/api/fills")
async def get_fills(limit: int = 50):
    if not _db:
        return []
    return await _db.get_fills(limit=limit)


@router.get("/api/pnl")
async def get_pnl(limit: int = 100):
    if not _db:
        return []
    return await _db.get_pnl_snapshots(limit=limit)


@router.get("/api/strategy_stats")
async def get_strategy_stats():
    if not _db:
        return []
    return await _db.get_all_strategy_stats()


@router.get("/api/risk_events")
async def get_risk_events(limit: int = 50):
    if not _db:
        return []
    return await _db.get_risk_events(limit=limit)


@router.get("/api/orderbook/{ticker}")
async def get_orderbook(ticker: str):
    """Fetch live orderbook for a ticker."""
    if not _scheduler:
        return {"error": "No client available"}
    try:
        ob = await _scheduler.client.get_market_orderbook(ticker)
        return ob.model_dump()
    except Exception as e:
        return {"error": str(e)}


@router.post("/api/kill_switch/activate")
async def activate_kill_switch():
    if not _scheduler:
        return {"error": "Scheduler not available"}
    await _scheduler.risk.activate_kill_switch("Manual activation via dashboard")
    await _scheduler.order_manager.cancel_all_orders()
    return {"status": "activated"}


@router.post("/api/kill_switch/deactivate")
async def deactivate_kill_switch():
    if not _scheduler:
        return {"error": "Scheduler not available"}
    await _scheduler.risk.deactivate_kill_switch()
    return {"status": "deactivated"}


@router.post("/api/config")
async def update_config(request: Request):
    """Update runtime config parameters."""
    body = await request.json()

    if _config and "strategies" in body:
        strats = body["strategies"]
        if "market_maker" in strats:
            for k, v in strats["market_maker"].items():
                if hasattr(_config.strategies.market_maker, k):
                    setattr(_config.strategies.market_maker, k, v)
        if "ladder_arb" in strats:
            for k, v in strats["ladder_arb"].items():
                if hasattr(_config.strategies.ladder_arb, k):
                    setattr(_config.strategies.ladder_arb, k, v)

    return {"status": "updated"}


@router.get("/api/stream")
async def sse_stream(request: Request):
    """SSE endpoint: pushes full dashboard state every 2 seconds."""

    async def event_generator():
        while True:
            if await request.is_disconnected():
                break

            try:
                data = {}
                if _db:
                    status = await get_status()
                    data["status"] = status
                    data["positions"] = await _db.get_all_positions()
                    data["orders"] = await _db.get_orders(limit=20)
                    data["fills"] = await _db.get_fills(limit=20)
                    data["pnl"] = await _db.get_pnl_snapshots(limit=50)
                    data["strategy_stats"] = await _db.get_all_strategy_stats()
                    data["risk_events"] = await _db.get_risk_events(limit=10)
                    data["manual_tickers"] = sorted(_scheduler.manual_tickers) if _scheduler else []

                yield {
                    "event": "update",
                    "data": json.dumps(data, default=str),
                }
            except Exception as e:
                logger.error("SSE error: %s", e)

            await asyncio.sleep(2)

    return EventSourceResponse(event_generator())
