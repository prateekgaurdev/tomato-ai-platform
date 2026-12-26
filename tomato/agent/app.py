"""The refund agent's web service: chat, session state and the demo page."""
import json
import pathlib
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from ..common import errors
from ..common.errors import ApiError
from ..common.redis import client
from ..common.text import read_json
from ..control.ratelimit import per_ip
from . import ledger
from .loop import run_turn
from .tools import rs

PAGE = pathlib.Path(__file__).parent / "templates" / "chat.html"


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield


app = FastAPI(title="Tomato refund agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
errors.install(app)


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz():
    await client().ping()
    return {"ok": True}


@app.api_route("/agent", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def page():
    return PAGE.read_text(encoding="utf8")


async def _customer(session_id: str) -> ledger.Customer:
    c = await ledger.customer(session_id) if isinstance(session_id, str) else None
    if c is None:
        raise ApiError(404, "session_not_found", "This demo session does not exist or has expired. Start a new one.")
    return c


async def _state(c: ledger.Customer) -> dict:
    """What the page shows beside the chat."""
    orders = [{"id": o.id, "restaurant": o.restaurant, "story": o.key, "paid": rs(o.paid_paise), "delivered_at": o.delivered_at.isoformat(),
               "minutes_late": max(0, int((o.delivered_at - o.promised_at).total_seconds() // 60)),
               "items": [{"id": i.id, "name": i.name, "price": rs(i.price_paise)} for i in o.items]} for o in await ledger.orders(c)]
    msgs = [{"role": s["message"]["role"], "content": s["message"]["content"], "trace_id": s["trace_id"], "checked": s["meta"].get("checked")}
            for s in await ledger.steps(c.session_id) if s["message"]["role"] in ("user", "assistant") and not s["message"].get("tool_calls")]
    return {"session_id": c.session_id, "name": c.name, "orders": orders, "refunds": await ledger.refunds(c), "messages": msgs}


@app.post("/agent/api/start")
async def start(request: Request):
    await per_ip(request, "agent-start", 30, 3600)
    return await _state(await ledger.new_customer("s-" + secrets.token_urlsafe(18)))


@app.get("/agent/api/session")
async def session(session_id: str):
    return await _state(await _customer(session_id))


@app.post("/agent/api/chat")
async def chat(request: Request):
    """One customer message. With "stream": true, each step is sent as it happens."""
    try:
        body = read_json(await request.body())
        text, kill = body["message"], body.get("chaos_after_refund")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ApiError(400, "invalid_request", "Send {\"session_id\", \"message\"}.") from None
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ApiError(400, "invalid_request", "The message must be 1 to 2,000 characters.", param="message")
    if kill not in (None, "groq", "gemini", "current"):
        raise ApiError(400, "invalid_request", "'chaos_after_refund' must be groq, gemini or current.", param="chaos_after_refund")
    c = await _customer(body.get("session_id"))
    await per_ip(request, "agent-chat", 120, 3600)
    events = run_turn(c, text.strip(), kill)
    if body.get("stream"):
        async def sse():
            async for e in events:
                yield "data: " + json.dumps(e, ensure_ascii=False) + "\n\n"
        return StreamingResponse(sse(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
    steps = [e async for e in events]
    last = steps[-1]
    return {**{k: last[k] for k in ("reply", "checked", "refunds", "trace_ids")}, "steps": steps[:-1]}
