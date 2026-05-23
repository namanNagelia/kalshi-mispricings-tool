"""FastAPI app for the dashboard."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dashboard.routes import create_router

STATIC_DIR = Path(__file__).parent / "static"


def create_app(scheduler) -> FastAPI:
    app = FastAPI(title="Kalshi bot")

    @app.middleware("http")
    async def always_revalidate(request, call_next):
        # Without this the browser keeps showing an old script after an update.
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(create_router(scheduler))
    return app
