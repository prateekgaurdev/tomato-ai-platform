"""Shadow traffic: try another model on a copy of real requests, after the user already has their answer."""
import asyncio
import json
import re
import time

import httpx

from ..common import db, settings


def agreement(a: str, b: str) -> float:
    """Shared words divided by all words. Rough, but it needs no second model to judge."""
    x, y = [set(re.findall(r"[\w\u0900-\u097f]+", t.lower())) for t in (a, b)]
    return round(len(x & y) / len(x | y), 3) if x | y else 1.0


def _text(m: dict) -> str:
    """Tool calls are compared by name. They are never run."""
    if m.get("tool_calls"):
        return " ".join("tool:" + t["function"]["name"] for t in m["tool_calls"])
    return m.get("content") or ""


async def compare(e: dict) -> None:
    body = {**e["body"], "messages": e["messages"], "model": e["shadow_model"]}
    out = err = None
    cost, t = 0, time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.post(settings.GATEWAY_URL + "/v1/chat/completions", json=body, headers={
                "Authorization": f"Bearer {settings.INTERNAL_KEY}", "X-Tomato-On-Behalf": e["team_id"], "X-Tomato-Pin": "1", "X-Tomato-Purpose": "shadow"})
        d = r.json()
        if r.status_code == 200:
            out, cost = _text(d["choices"][0]["message"]), round(float(r.headers.get("x-tomato-cost-inr", 0)) * 1_000_000)
        else:
            err = d["error"]["message"][:300]
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as x:
        err = type(x).__name__
    first = e["output"]
    if first.startswith("{") and '"tool_calls"' in first:
        first = _text(json.loads(first))
    await (await db.pool()).execute(
        """insert into shadow_results (trace_id, team_id, route, primary_model, shadow_model, primary_ms, shadow_ms, primary_cost, shadow_cost,
             primary_output, shadow_output, agreement, error) values ($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) on conflict do nothing""",
        e["trace_id"], e["team_id"], e["route"], e["primary_model"], e["shadow_model"], e["primary_ms"], round((time.perf_counter() - t) * 1000),
        e["primary_cost"], cost, first[:4000], out and out[:4000], agreement(first, out) if out is not None else None, err)


async def handle(entries: list[tuple[str, dict]]) -> list[str]:
    """Best effort: every copy is tried once, whatever happens."""
    await asyncio.gather(*[compare(json.loads(f["d"])) for _, f in entries], return_exceptions=True)
    return [eid for eid, _ in entries]
