"""The public lab: five experiments a visitor can run against the live system.

Each one does the real thing, then counts what happened in the ledger, the traces or Redis. "passed" comes from
those counts, so an experiment can fail in public. Two of them use the simulated provider and say so.
"""
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from ..common import db, settings
from ..common.config_store import create_team, team_by_key
from ..common.errors import ApiError
from ..common.money import cost_micro, rupees
from ..gateway import breaker, budget, catalog
from ..gateway.redact import normalise
from .ratelimit import ip_of, per_ip

router = APIRouter(prefix="/api/lab")
Events = AsyncIterator[dict]


async def _team(**kw):
    """A throwaway team for one run."""
    key = await create_team("lab-" + uuid.uuid4().hex[:6], kind="lab", pool="shared", expires_days=1, rpm=600, **kw)
    return key, await team_by_key(key)


async def _ask(http, key, text, model="auto", system=None, **body) -> httpx.Response:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": text}]
    return await http.post(settings.GATEWAY_URL + "/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                           json={"model": model, "messages": msgs, "max_tokens": 150, **body})


def _answer(r: httpx.Response) -> str:
    d = r.json()
    return (d["choices"][0]["message"].get("content") or "") if r.status_code == 200 else d.get("error", {}).get("message", "")


def _text(body: dict, name: str, default: str) -> str:
    v = body.get(name) or default
    if not isinstance(v, str) or len(v) > 300:
        raise ApiError(400, "invalid_request", f"'{name}' must be text of up to 300 characters.", param=name)
    return v


async def refund_failover(http, body) -> Events:
    s = (await http.post(settings.AGENT_URL + "/agent/api/start")).json()
    order = next(o for o in s["orders"] if o["story"] == "cold")
    text = f"My biryani from order {order['id']} was cold. Please refund it."
    yield {"type": "customer", "text": text, "name": s["name"]}
    last, killed, after = {}, None, None
    async with http.stream("POST", settings.AGENT_URL + "/agent/api/chat", json={
            "session_id": s["session_id"], "message": text, "chaos_after_refund": "current", "stream": True}) as r:
        async for line in r.aiter_lines():
            if line.startswith("data: "):
                e = last = json.loads(line[6:])
                killed = e["provider"] if e["type"] == "chaos" else killed
                after = e["provider"] if e["type"] == "model" and killed and e["ok"] else after
                if e["type"] != "reply":
                    yield {k: e.get(k) for k in ("type", "provider", "model", "ms", "name", "result", "trace_id", "ok", "attempts") if k in e}
    rows = await (await db.pool()).fetch("select amount_paise, status from shop.refunds where order_id=$1", order["id"])
    yield {"type": "done", "passed": len(rows) == 1 and rows[0]["status"] == "paid" and bool(after) and after != killed and bool(last.get("reply")),
           "order_id": order["id"], "reply": last.get("reply"), "session_id": s["session_id"], "trace_ids": last.get("trace_ids", []),
           "numbers": {"refunds": len(rows), "amount_paise": sum(r["amount_paise"] for r in rows), "killed": killed, "answered_by": after},
           "facts": [f"{(killed or 'no provider').capitalize()} was switched off right after the refund", f"{(after or 'nobody').capitalize()} finished the conversation",
                     f"The ledger has {len(rows)} refund{'s' * (len(rows) != 1)} for {order['id']}"]}


async def budget_race(http, body) -> Events:
    m = await catalog.model("mock-slow")                    # 2 s per answer, so all 30 calls really overlap
    one = cost_micro(m.in_milli, m.out_milli, 130, 1024)
    key, team = await _team(budget_micro=one * 10, cache_enabled=False, allow_mock=True)
    yield {"type": "note", "text": f"New team with ₹{rupees(one * 10):.3f}: enough to hold ten calls at once"}
    got: asyncio.Queue = asyncio.Queue()

    async def call(i: int) -> None:
        r = await _ask(http, key, f"call {i}", model=m.name, max_tokens=1024)
        await got.put({"type": "call", "n": i, "status": r.status_code, "trace_id": r.headers.get("x-tomato-trace-id")})
    tasks = [asyncio.create_task(call(i)) for i in range(30)]
    codes, ids = [], []
    for _ in tasks:
        e = await got.get()
        codes.append(e["status"])
        ids.append(e["trace_id"])
        yield e
    u = await budget.usage(team)
    n = {"sent": 30, "answered": codes.count(200), "refused": codes.count(429), "spent_micro": u["spent"], "budget_micro": one * 10}
    yield {"type": "done", "simulated": True, "numbers": n, "trace_ids": ids[:3],
           "passed": n["answered"] >= 1 and n["refused"] >= 1 and n["answered"] + n["refused"] == 30 and u["spent"] <= one * 10 and u["reserved"] == 0,
           "facts": [f"{n['answered']} answered, {n['refused']} refused with a clear 429", f"Spent ₹{rupees(u['spent']):.4f} of ₹{rupees(one * 10):.4f}"]}


async def near_miss(http, body) -> Events:
    qs = [_text(body, "question", "How long does a refund take for a 500 rupee order?"),
          _text(body, "reworded", "For a 500 rupee order, how much time does the refund take?"),
          _text(body, "changed", "How long does a refund take for a 5000 rupee order?")]
    key, _ = await _team(budget_micro=2_000_000)
    steps = []
    for label, q in zip(("first", "reworded", "one fact changed"), qs):
        r = await _ask(http, key, q, system="You answer food delivery questions in three or four short sentences.")
        if r.status_code != 200:
            raise ApiError(503, "lab_unavailable", _answer(r) or "The gateway could not answer.")
        h = r.headers
        steps.append({"type": "step", "label": label, "question": q, "cache": h["x-tomato-cache"], "reason": h.get("x-tomato-cache-reason", ""), "answer": _answer(r),
                      "cost_inr": float(h.get("x-tomato-cost-inr", 0)), "ms": round(r.elapsed.total_seconds() * 1000), "trace_id": h["x-tomato-trace-id"]})
        yield steps[-1]
    yield {"type": "done", "passed": [s["cache"] for s in steps] == ["miss", "hit", "miss"], "trace_ids": [s["trace_id"] for s in steps],
           "facts": [f"Rewording: {steps[1]['cache']} ({steps[1]['reason']})", f"Changed fact: {steps[2]['cache']} ({steps[2]['reason']})"]}


async def hindi_pii(http, body) -> Events:
    text = _text(body, "text", "mera number nau aath saat chhe paanch chaar teen do ek shunya hai")
    key, _ = await _team(budget_micro=1_000_000)
    r = await _ask(http, key, text, system="In one short line, say which personal details you can see in the message. Quote them exactly.")
    tid, p, t = r.headers.get("x-tomato-trace-id"), await db.pool(), None
    for _ in range(40):
        t = await p.fetchrow("select input, output, redactions, cache_status, cache_reason, provider from traces where trace_id=$1", tid)
        if t:
            break
        await asyncio.sleep(0.15)
    if t is None:
        raise ApiError(503, "lab_unavailable", "The trace has not arrived yet. Try again.")
    stored = next(m["content"] for m in t["input"] if m["role"] == "user")
    left = re.search(r"\d(?:\W?\d){9}", normalise(stored + " " + (t["output"] or ""))[0])
    yield {"type": "done", "passed": bool(t["redactions"]) and not left and r.status_code == 200, "sent": text, "stored": stored, "model_said": _answer(r),
           "trace_ids": [tid], "numbers": {"found": t["redactions"]}, "provider": t["provider"], "cache": f"{t['cache_status']} ({t['cache_reason']})",
           "facts": [f"Found: {', '.join(f'{n} {k.lower()}' for k, n in t['redactions'].items()) or 'nothing'}", "The provider and the trace received only the placeholder"
                     if t["redactions"] else "There was nothing to hide in this message"]}


async def breaker_demo(http, body) -> Events:
    _, team = await _team(budget_micro=1_000_000, cache_enabled=False, allow_mock=True)
    scope, state, seen = f"sim:{team.team_id}", "closed", []

    async def call(model: str, label: str) -> dict:
        nonlocal state
        r = await http.post(settings.GATEWAY_URL + "/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "ping"}]},
                            headers={"Authorization": f"Bearer {settings.INTERNAL_KEY}", "X-Tomato-On-Behalf": team.team_id, "X-Tomato-Pin": "1"})
        now = await breaker.state(scope, "mock")
        e = {"type": "step", "label": label, "status": r.status_code, "ms": round(r.elapsed.total_seconds() * 1000), "state": now["state"],
             "failures": now["failures"], "changed": now["state"] != state, "trace_id": r.headers.get("x-tomato-trace-id")}
        state = now["state"]
        seen.append(e)
        return e
    for i in range(1, 6):
        yield await call("mock-down", f"Call {i} to a broken provider, with a retry")
        if state == "open":
            break
    skipped = await call("mock-fast", "Call while the breaker is open")
    yield skipped
    while (wait := (await breaker.state(scope, "mock"))["retry_in_s"]) > 0:
        yield {"type": "wait", "seconds": wait}
        await asyncio.sleep(1)
    await asyncio.sleep(0.6)
    yield await call("mock-fast", "One test call is let through")
    yield await call("mock-fast", "A second test call")
    yield {"type": "done", "simulated": True, "trace_ids": [s["trace_id"] for s in seen][-3:], "steps_total": len(seen),
           "passed": [s["state"] for s in seen if s["changed"]] == ["open", "half_open", "closed"] and skipped["status"] == 503,
           "facts": [f"Each call is tried twice, so {len(seen) - 3} calls gave the 5 failures that open the breaker", f"While open, a call was refused in {skipped['ms']} ms without touching the provider", "Closed again after two good test calls"]}


LAB = {"refund-failover": (refund_failover, 12), "budget-race": (budget_race, 30), "near-miss": (near_miss, 20), "hindi-pii": (hindi_pii, 30), "breaker": (breaker_demo, 20)}


@router.post("/{name}")
async def run(name: str, request: Request):
    """Run one experiment. With "stream": true every event is sent as it happens."""
    if name not in LAB:
        raise ApiError(404, "not_found", "No such experiment.")
    fn, limit = LAB[name]
    raw = await request.body()
    try:
        body = json.loads(raw) if raw.strip() else {}
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "Send a JSON object.")
    for k in ("text", "question", "reworded", "changed"):
        _text(body, k, "ok")
    await per_ip(request, f"lab-{name}", limit, 3600)

    async def events() -> Events:
        # The agent has per-visitor limits too, so tell it who is really asking.
        async with httpx.AsyncClient(timeout=90, headers={"X-Real-IP": ip_of(request)}, limits=httpx.Limits(max_connections=60)) as http:
            async for e in fn(http, body):
                yield e
    if body.get("stream"):
        async def sse():
            try:
                async for e in events():
                    yield "data: " + json.dumps(e, ensure_ascii=False) + "\n\n"
            except (ApiError, httpx.HTTPError, KeyError, StopIteration) as e:
                yield "data: " + json.dumps({"type": "error", "message": getattr(e, "message", "The experiment could not finish. Try again shortly.")}) + "\n\n"
        return StreamingResponse(sse(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
    all_ = [e async for e in events()]
    return {"simulated": False, **{k: v for k, v in all_[-1].items() if k != "type"}, "steps": all_[:-1]}
