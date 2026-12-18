"""The M&M API. Prefixed /api, like every route, so Vite's proxy finds it."""

from datetime import datetime

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from .deaths import Broadcast
from .game import MonstersAndMemories


class NudgeRequest(BaseModel):
    delta: int = Field(ge=-10, le=10)


def make_router(game: MonstersAndMemories, broadcast: Broadcast) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/mnm")
    async def get_status():
        """Is the backend reading the game? Pushed as `type: "mnm"` on change."""
        return game.status()

    # --- death counter (Phase 14) ---------------------------------------------
    @router.get("/deaths")
    async def get_deaths():
        return game.deaths.snapshot()

    @router.post("/deaths/reset")
    async def reset_deaths():
        """New stream: count deaths from now on."""
        snapshot = game.deaths.reset()
        await broadcast({"type": "deaths", **snapshot})
        return snapshot

    @router.post("/deaths/adjust")
    async def adjust_deaths(req: NudgeRequest):
        """Manual correction -- e.g. -1 when the Ledger counted a death that wasn't."""
        snapshot = game.deaths.nudge(req.delta)
        await broadcast({"type": "deaths", **snapshot})
        return snapshot

    # --- Ledger -----------------------------------------------------------------
    @router.get("/ledger/summary")
    async def ledger_summary(since: datetime | None = None, owner: str | None = None):
        """Stats from `since` on -- by default, since the death counter's stream began."""
        return game.ledger.summary(since or game.deaths.session_start, owner)

    @router.get("/ledger/recent")
    async def ledger_recent(limit: int = Query(50, ge=1, le=500), kind: str | None = None):
        return game.ledger.recent(limit, kind)

    # --- zone banner ------------------------------------------------------------
    @router.get("/zone")
    async def get_zone():
        """Where you are now, as of the last zone-in Player.log recorded."""
        return game.zones.snapshot()

    return router
