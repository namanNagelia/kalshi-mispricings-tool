"""FastAPI app initialization."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dashboard.routes import create_router


def create_app(scheduler=None, db=None, config=None, main_loop=None) -> FastAPI:
    """Create and configure the FastAPI dashboard app."""
    app = FastAPI(title="Kalshi Trading Bot Dashboard")

    # Mount static files
    static_dir = Path(__file__).parent / "static"
    static_dir.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Include routes
    router = create_router(scheduler=scheduler, db=db, config=config, main_loop=main_loop)
    app.include_router(router)

    return app
