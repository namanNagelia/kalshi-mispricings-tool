"""Dashboard endpoints: one state snapshot to read, a few actions to take."""

from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse

INDEX = Path(__file__).parent / "static" / "index.html"


def from_dashboard(x_kalshi_bot: str = Header(default="")):
    """Actions here can spend money, so refuse requests another website could forge.

    A browser will not let a foreign page send a custom header without asking
    this server first, and this server never says yes.
    """
    if x_kalshi_bot != "1":
        raise HTTPException(status_code=403, detail="Use the dashboard")


def create_router(scheduler) -> APIRouter:
    router = APIRouter()
    actions = APIRouter(prefix="/api", dependencies=[Depends(from_dashboard)])

    @router.get("/", response_class=HTMLResponse)
    async def index():
        return INDEX.read_text()

    @router.get("/api/state")
    async def state():
        return scheduler.state()

    @actions.post("/opportunities/{opportunity_id}/trade")
    async def trade(opportunity_id: str):
        return {"message": await scheduler.trade(opportunity_id)}

    @actions.post("/opportunities/{opportunity_id}/skip")
    async def skip(opportunity_id: str):
        scheduler.skip(opportunity_id)
        return {"message": "Skipped"}

    @actions.post("/orders/{order_id}/cancel")
    async def cancel(order_id: str):
        return {"message": await scheduler.cancel_order(order_id)}

    @actions.post("/pause")
    async def pause():
        return {"message": await scheduler.pause()}

    @actions.post("/resume")
    async def resume():
        return {"message": scheduler.resume()}

    router.include_router(actions)
    return router
