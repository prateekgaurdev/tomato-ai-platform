"""The gateway service: the data plane every team calls."""
import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from ..common import db, errors
from ..common.errors import ApiError
from ..common.redis import client
from ..common.text import read_json
from . import catalog, embed, pipeline, sse, trace


@asynccontextmanager
async def lifespan(_: FastAPI):
    background = [asyncio.create_task(trace.ship_forever())]
    if os.environ.get("EMBED_WARM") != "off":
        background.append(asyncio.create_task(embed.warm()))
    yield
    await sse.wait_for_running()               # let open streams finish and be charged before we stop
    await trace.drain()
    for t in background:
        t.cancel()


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


@app.post("/v1/feedback")
async def feedback(request: Request):
    """Thumbs up (1) or down (-1) for one answer. Feeds the A/B comparison."""
    team, _ = await pipeline.authenticate(request)
    try:
        body = read_json(await request.body())
        trace_id, score = str(body["trace_id"]), body["score"]
    except (ValueError, KeyError, TypeError):
        raise ApiError(400, "invalid_request", "Send {\"trace_id\": \"tr_...\", \"score\": 1 or -1}.") from None
    if score not in (1, -1) or isinstance(score, bool):
        raise ApiError(400, "invalid_request", "'score' must be 1 or -1.", param="score")
    row = await (await db.pool()).fetchval(
        """insert into feedback (trace_id, team_id, score)
           select trace_id, team_id, $3 from traces where trace_id = $1 and team_id = $2::uuid
           on conflict (trace_id) do update set score = $3 returning 1""", trace_id, team.team_id, score)
    if not row:
        raise ApiError(404, "not_found", "No trace with this ID for your team yet.", param="trace_id")
    return {"ok": True}


@app.get("/v1/traces/{trace_id}")
async def get_trace(trace_id: str, request: Request):
    """A team can read its own trace with its own key. Traces arrive about a second after the answer."""
    team, _ = await pipeline.authenticate(request)
    row = await (await db.pool()).fetchrow("select * from traces where trace_id=$1 and team_id=$2::uuid", trace_id, team.team_id)
    if row is None:
        raise ApiError(404, "not_found", "No trace with this ID for your team yet.", param="trace_id")
    hidden = {"key_id", "team_id", "experiment_id"}
    return {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in dict(row).items() if k not in hidden}


@app.get("/v1/models")
async def list_models(request: Request):
    team, _ = await pipeline.authenticate(request)
    names = [(m.name, m.provider) for m in await catalog.models() if m.provider != "mock" or team.allow_mock]
    return {"object": "list", "data": [{"id": n, "object": "model", "created": 0, "owned_by": o}
                                       for n, o in [("auto", "tomato"), *[(r, "tomato") for r in team.routes], *names]]}
