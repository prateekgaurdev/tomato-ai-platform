"""The gateway service: the data plane every team calls."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from ..common import errors
from ..common.redis import client
from . import catalog, pipeline, sse, trace


@asynccontextmanager
async def lifespan(_: FastAPI):
    shipper = asyncio.create_task(trace.ship_forever())
    yield
    await sse.wait_for_running()               # let open streams finish and be charged before we stop
    await trace.drain()
    shipper.cancel()


app = FastAPI(title="Tomato gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
errors.install(app)
app.add_route("/v1/chat/completions", pipeline.chat, methods=["POST"])


@app.get("/livez")
async def livez():
    return {"ok": True}


@app.get("/healthz")
async def healthz():
    await client().ping()
    return {"ok": True}


@app.get("/v1/models")
async def list_models(request: Request):
    team, _ = await pipeline.authenticate(request)
    names = [(m.name, m.provider) for m in await catalog.models() if m.provider != "mock" or team.allow_mock]
    return {"object": "list", "data": [{"id": n, "object": "model", "created": 0, "owned_by": o}
                                       for n, o in [("auto", "tomato"), *[(r, "tomato") for r in team.routes], *names]]}
