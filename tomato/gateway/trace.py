"""Traces leave the hot path here: put on an in-process queue, and a background task ships them to Redis.

emit() never waits. If the queue is full the trace is dropped and counted; money does not depend on it.
"""
import asyncio
import json
import logging
import random
import time

from ..common.redis import REDIS_DOWN, client
from ..common.text import scrub
from .context import Ctx
from .redact import RedactionState, redact_text

log = logging.getLogger("tomato.trace")

STREAM, SHADOW = "traces", "shadow"
KEEP_TEXT, KEEP_MESSAGE = 60_000, 8_000        # characters of the input that a trace keeps, in all and per message
_queue: asyncio.Queue = asyncio.Queue(maxsize=10_000)
_dropped = 0


def put(stream: str, event: dict) -> None:
    global _dropped
    try:
        _queue.put_nowait((stream, event))
    except asyncio.QueueFull:
        _dropped += 1


def short(messages: list[dict]) -> list[dict]:
    """The input as a trace keeps it. A 2 MB request must not become a 2 MB row, so very long text is cut."""
    out, left = [], KEEP_TEXT
    first = messages[0] if messages and messages[0]["role"] in ("system", "developer") else None
    for m in reversed(messages):                       # the newest messages explain the answer best
        size = len(m["content"]) if isinstance(m.get("content"), str) and not m.get("tool_calls") else len(json.dumps(m, ensure_ascii=False))
        if size > KEEP_MESSAGE:
            text = m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("tool_calls") or m.get("content"), ensure_ascii=False)
            m, size = {"role": m["role"], "content": f"{text[:KEEP_MESSAGE]} [{len(text) - KEEP_MESSAGE:,} more characters]"}, KEEP_MESSAGE
        left -= size + 50
        if left < (KEEP_MESSAGE if first is not None and m is not first else 0):
            break
        out.append(m)
    if first is not None and len(out) < len(messages):
        text = str(first.get("content") or "")
        out.append({"role": first["role"], "content": text[:KEEP_MESSAGE]})
    return out[::-1]


def _simulated(ctx: Ctx) -> bool:
    """Lab and load-test traffic, including calls refused before a model was chosen."""
    if ctx.model:
        return ctx.model.provider == "mock"
    return ctx.team.allow_mock and ctx.requested_model.startswith("mock-")


def emit(ctx: Ctx, status: int, error_code: str | None = None, output: str | None = None) -> None:
    ctx.first_byte()
    tried = [a for a in ctx.attempts if not a.get("skipped")]
    put(STREAM, {
        "trace_id": ctx.trace_id, "ts": ctx.ts, "team_id": ctx.team.team_id,
        "key_id": None if ctx.team.key_id == "internal" else ctx.team.key_id,
        "route": ctx.route, "policy": ctx.policy, "requested_model": ctx.requested_model[:120],
        "provider": ctx.model.provider if ctx.model else None, "model": ctx.model.name if ctx.model else None,
        "status": status, "error_code": error_code, "stream": ctx.stream, "attempts": ctx.attempts,
        "fallback": len({a["model"] for a in tried}) > 1, "prompt_tokens": ctx.prompt_tokens,
        "completion_tokens": ctx.completion_tokens, "cost_micro": ctx.cost_micro, "ttft_ms": round(ctx.ttft_ms),
        "latency_ms": round((time.perf_counter() - ctx.t0) * 1000), "overhead_ms": round(ctx.overhead_ms, 2),
        "cache_status": ctx.cache_status, "cache_reason": ctx.cache_reason, "redactions": ctx.redactions,
        "prompt_name": ctx.prompt_name, "prompt_version": ctx.prompt_version, "experiment_id": ctx.experiment_id,
        "arm": ctx.arm, "chaos": ",".join(sorted(ctx.chaos)) or None, "schema_repaired": ctx.schema_repaired,
        "simulated": _simulated(ctx), "purpose": ctx.purpose, "parent_id": ctx.parent_id,
        # A request refused before redaction keeps no text at all.
        "input": short(ctx.body.get("messages") or []) if ctx.redacted else None, "output": (output or "")[:20_000]})


def shadow(ctx: Ctx, output: str) -> None:
    """Queue a redacted copy for the candidate model, if this route is being shadowed."""
    s = ctx.shadow
    if not s or ctx.pinned or not ctx.model or ctx.cache_status == "hit" or random.random() * 100 >= s["pct"]:
        return
    if len(str(ctx.body["messages"])) > KEEP_TEXT:            # too big to copy; nobody compares models on a request this long
        return
    keep = ("tools", "response_format", "temperature", "max_tokens", "max_completion_tokens")
    put(SHADOW, {"trace_id": ctx.trace_id, "team_id": ctx.team.team_id, "route": ctx.route, "messages": ctx.body["messages"],
                 "body": {k: ctx.body[k] for k in keep if ctx.body.get(k) is not None}, "output": output, "primary_model": ctx.model.name,
                 "shadow_model": s["model"], "primary_ms": round((time.perf_counter() - ctx.t0) * 1000), "primary_cost": ctx.cost_micro})


def _encode(event: dict) -> str:
    """Runs after the response has gone, so redacting the model's output costs the caller nothing."""
    if event.get("output"):
        event["output"] = redact_text(event["output"], RedactionState())
    return json.dumps(scrub(event), ensure_ascii=False)


async def ship_forever() -> None:
    """Move traces from this process to a Redis Stream in batches."""
    global _dropped
    batch: list = []
    while True:
        try:
            if not batch:
                batch.append(await _queue.get())
            while len(batch) < 200 and not _queue.empty():
                batch.append(_queue.get_nowait())
            ready = [(stream, _encode(e)) for stream, e in batch]
            async with client().pipeline(transaction=False) as p:
                for stream, d in ready:
                    p.xadd(stream, {"d": d}, maxlen=200_000, approximate=True)
                if _dropped:
                    p.incrby("traces:dropped", _dropped)
                await p.execute()
            batch, _dropped = [], 0
        except REDIS_DOWN:
            await asyncio.sleep(1)                     # keep the batch and try again
        except Exception:                              # one bad event must not stop every later trace
            log.exception("dropping %d traces", len(batch))
            _dropped, batch = _dropped + len(batch), []


async def drain(timeout: float = 3) -> None:
    end = time.monotonic() + timeout
    while not _queue.empty() and time.monotonic() < end:
        await asyncio.sleep(0.05)
