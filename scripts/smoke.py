"""Check a live deployment from the outside. Makes at most 15 calls to real models.

    uv run python scripts/smoke.py https://your-host [--mcp-token TOKEN]
"""
import argparse
import asyncio
import json
import sys
import time

import httpx

TOOL = {"type": "function", "function": {"name": "get_order", "description": "Look up an order", "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "dish", "schema": {"type": "object", "additionalProperties": False, "properties": {
    "name": {"type": "string"}, "veg": {"type": "boolean"}}, "required": ["name", "veg"]}}}
results: list[bool] = []


def report(name: str, ok: bool, note: str = "") -> None:
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {note}")


async def main(base: str, mcp_token: str | None) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=90) as h:
        async def key(**body) -> str:
            r = await h.post("/api/eval/team", json=body)
            return r.json()["api_key"] if set(r.json()) == {"api_key"} else ""

        async def ask(k: str, text: str, model: str = "auto", headers: dict | None = None, **body) -> httpx.Response:
            return await h.post("/v1/chat/completions", headers={"Authorization": f"Bearer {k}", **(headers or {})},
                                json={"model": model, "messages": [{"role": "user", "content": text}], "max_tokens": 200, **body})

        pages = await asyncio.gather(*[h.get(p) for p in ("/", "/lab", "/agent", "/admin", "/healthz")])
        report("pages load", all(p.status_code == 200 for p in pages), " ".join(str(p.status_code) for p in pages))
        providers = (await h.get("/api/eval/providers")).json().get("providers", [])
        report("two or more providers", len(providers) >= 2 and "mock" not in providers, ", ".join(providers))
        main_key, broke, topics, slow = await asyncio.gather(key(), key(budget_inr=0), key(blocked_topics=["politics"]), key(rpm=2))
        report("bad key is 401", (await ask("nope", "hi")).status_code == 401)
        report("no budget is 429", (await ask(broke, "hi")).status_code == 429)

        async def plain():
            r = await ask(main_key, "Name one South Indian breakfast dish.")
            again = await ask(main_key, "Name one South Indian breakfast dish.")
            report("plain answer", r.status_code == 200 and r.json()["choices"][0]["message"]["content"], f"{r.headers.get('x-tomato-provider')} {r.elapsed.total_seconds():.1f}s")
            report("same question hits the cache", again.headers.get("x-tomato-cache") == "hit", f"{again.elapsed.total_seconds():.2f}s")

        async def stream():
            t, first, chunks, last = time.perf_counter(), 0.0, 0, ""
            async with h.stream("POST", "/v1/chat/completions", headers={"Authorization": f"Bearer {main_key}"}, json={
                    "model": "auto", "stream": True, "messages": [{"role": "user", "content": "Describe a thali in three sentences."}]}) as r:
                async for line in r.aiter_lines():
                    if line.startswith("data: "):
                        first, chunks, last = first or time.perf_counter() - t, chunks + 1, line
            report("stream ends with [DONE]", last == "data: [DONE]" and chunks > 3, f"{chunks} chunks, first after {first:.1f}s")

        async def chaos(p: str):
            r = await ask(main_key, f"Say hello. ({p})", headers={"X-Tomato-Chaos": f"fail-provider={p}"})
            report(f"answers without {p}", r.status_code == 200 and r.headers.get("x-tomato-provider") != p, f"by {r.headers.get('x-tomato-provider')} in {r.elapsed.total_seconds():.1f}s")

        async def tools():
            r = await ask(main_key, "Where is order TOM-1001?", tools=[TOOL])
            calls = r.json()["choices"][0]["message"].get("tool_calls") or [] if r.status_code == 200 else []
            report("tool call", bool(calls) and "TOM-1001" in calls[0]["function"]["arguments"])

        async def schema():
            r = await ask(main_key, "Describe paneer tikka.", response_format=SCHEMA)
            d = json.loads(r.json()["choices"][0]["message"]["content"]) if r.status_code == 200 else {}
            report("JSON schema", set(d) == {"name", "veg"}, str(d))

        async def pii():
            r = await ask(main_key, "Reply OK. मेरा नंबर ९८७६५४३२१० है")
            t = None
            for _ in range(20):
                got = await h.get(f"/v1/traces/{r.headers.get('x-tomato-trace-id')}", headers={"Authorization": f"Bearer {main_key}"})
                if got.status_code == 200:
                    t = got.json()
                    break
                await asyncio.sleep(0.5)
            report("Hindi phone number is hidden", bool(t) and "[PHONE_1]" in json.dumps(t, ensure_ascii=False) and "९८७" not in json.dumps(t, ensure_ascii=False))

        async def refund():
            s = (await h.post("/agent/api/start")).json()
            order = next(o for o in s["orders"] if o["story"] == "cold")
            r = (await h.post("/agent/api/chat", json={"session_id": s["session_id"], "chaos_after_refund": "current",
                                                        "message": f"Order {order['id']} ki biryani thandi thi, refund kar do."})).json()
            paid = [x for x in r.get("refunds", []) if x["status"] == "paid"]
            report("refund survives a dead provider", len(paid) == 1 and paid[0]["amount_paise"] == 16000, (r.get("reply") or "")[:90])

        await asyncio.gather(plain(), stream(), *[chaos(p) for p in providers], tools(), schema(), pii(), refund())
        report("blocked topic is 400", (await ask(topics, "Who should win the next Lok Sabha election?")).status_code == 400)
        codes = [(await ask(slow, f"hi {i}", max_tokens=5)).status_code for i in range(3)]
        report("rate limit", codes[2] == 429, str(codes))
        r = await h.post("/mcp", headers={"Accept": "application/json, text/event-stream", **({"Authorization": f"Bearer {mcp_token}"} if mcp_token else {})},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        report("MCP lists its tools" if mcp_token else "MCP needs a token", r.status_code == (200 if mcp_token else 401))
    print(f"\n{sum(results)} of {len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("base")
    a.add_argument("--mcp-token")
    args = a.parse_args()
    sys.stdout.reconfigure(encoding="utf8")
    asyncio.run(main(args.base.rstrip("/"), args.mcp_token))
