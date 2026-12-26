"""A fake LLM provider. Used by tests, the load test and two lab experiments. Never by real traffic.

It speaks the OpenAI format on /{provider}/chat/completions, so the real adapters can be pointed at it.
Behaviour comes from the model name (mock-down, mock-cut, ...) or, in tests, from POST /control.
"""
import asyncio
import json
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock provider")
S: dict = {"modes": {}, "rules": [], "received": []}


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/control")
async def control(body: dict):
    """{"modes": {"groq": "down"}, "rules": [{"match": "text", "reply": ..., "times": 1}]}"""
    S["modes"] = body.get("modes", {})
    S["rules"] = body.get("rules", [])
    S["received"].clear()
    return {"ok": True}


@app.get("/received")
async def received():
    return S["received"]


def _reply(body: dict) -> dict:
    """The assistant message for this request: a scripted rule if one matches, else fixed text."""
    text = json.dumps(body.get("messages"), ensure_ascii=False)
    for r in S["rules"]:
        if r["match"] in text and r.get("times", 1) != 0 and r.get("model", body["model"]) == body["model"]:
            r["times"] = r.get("times", 1) - 1
            m = r["reply"]
            return m if isinstance(m, dict) else {"content": m}
    if body["model"] == "mock-badjson":
        return {"content": "this is not json"}
    return {"content": "This is a reply from the simulated provider."}


def _usage(body: dict, msg: dict) -> dict:
    p = 5 + len(json.dumps(body.get("messages"))) // 4
    c = max(1, len(msg.get("content") or "") // 4 + 12 * len(msg.get("tool_calls") or []))
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _pieces(msg: dict) -> list[dict]:
    out = [{"content": w} for w in _words(msg.get("content") or "")]
    for i, tc in enumerate(msg.get("tool_calls") or []):
        args = tc["function"]["arguments"]
        head = {k: v for k, v in tc.items() if k != "function"}
        out.append({"tool_calls": [{"index": i, **head, "function": {"name": tc["function"]["name"], "arguments": ""}}]})
        for j in range(0, len(args), 8):
            out.append({"tool_calls": [{"index": i, "function": {"arguments": args[j:j + 8]}}]})
    return out


def _words(s: str) -> list[str]:
    parts = s.split(" ")
    return [p if i == 0 else " " + p for i, p in enumerate(parts)] if s else []


@app.post("/{provider}/chat/completions")
async def completions(provider: str, req: Request):
    body = await req.json()
    S["received"] = S["received"][-200:] + [{"provider": provider, "auth": bool(req.headers.get("authorization")), "body": body}]
    model = body["model"]
    mode = S["modes"].get(f"{provider}/{model}") or S["modes"].get(provider) or {
        "mock-down": "down", "mock-cut": "cut", "mock-nousage": "nousage", "mock-slow": "slow"}.get(model, "ok")
    errors = {"down": 500, "rate": 429, "busy": 429, "quota": 429, "bad": 400, "auth": 401}
    if mode in errors:
        return JSONResponse({"error": {"message": f"simulated {mode}"}}, errors[mode],
                            headers={"retry-after": {"rate": "7", "busy": "1", "quota": "600"}[mode]} if errors[mode] == 429 else None)
    if mode == "hang":
        await asyncio.sleep(60)
    first, gap = (1.5, 0.05) if mode == "slow" else (0.15, 0.01) if provider == "mock" else (0.005, 0)
    await asyncio.sleep(first)
    msg = _reply(body)
    usage = None if mode == "nousage" else _usage(body, msg)
    rid, finish = "chatcmpl-" + uuid.uuid4().hex, "tool_calls" if msg.get("tool_calls") else "stop"
    base = {"id": rid, "created": 0, "model": model}

    if not body.get("stream"):
        await asyncio.sleep(gap * 10)
        out = {**base, "object": "chat.completion", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": None, **msg}, "finish_reason": finish}]}
        return {**out, "usage": usage} if usage else out

    async def sse():
        def ev(delta, fin=None, **extra):
            return "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": delta, "finish_reason": fin}], **extra}) + "\n\n"
        yield ev({"role": "assistant", "content": ""})
        for n, piece in enumerate(_pieces(msg)):
            if mode == "cut" and n == 3:
                return                             # the connection just ends: no finish_reason, no [DONE]
            yield ev(piece)
            await asyncio.sleep(gap)
        yield ev({}, finish)
        if usage and (body.get("stream_options") or {}).get("include_usage"):
            yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")
