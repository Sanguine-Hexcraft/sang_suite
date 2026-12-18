"""The PoE2 API: build links, edited from the dashboard's PoE2 tab."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .builds import Builds


class BuildBody(BaseModel):
    name: str
    url: str
    make_current: bool = False


class CurrentBody(BaseModel):
    key: str


def make_router(builds: Builds) -> APIRouter:
    router = APIRouter(prefix="/api/poe2")

    @router.get("/builds")
    async def get_builds():
        return builds.state()

    @router.put("/builds/{key}")
    async def put_build(key: str, body: BuildBody):
        if reason := builds.put(key, body.name, body.url, body.make_current):
            raise HTTPException(422, reason)
        return builds.state()

    @router.delete("/builds/{key}")
    async def delete_build(key: str):
        if not builds.remove(key):
            raise HTTPException(404, "no such build")
        return builds.state()

    @router.post("/builds/current")
    async def set_current(body: CurrentBody):
        if not builds.set_current(body.key):
            raise HTTPException(404, "no such build")
        return builds.state()

    return router
