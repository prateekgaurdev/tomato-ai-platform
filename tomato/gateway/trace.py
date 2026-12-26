"""Traces leave the hot path here: put on an in-process queue, and a background task ships them to Redis.

emit() never waits. If the queue is full the trace is dropped and counted; money does not depend on it.
"""
import asyncio
import json
import time

from ..common.redis import REDIS_DOWN, client
from .context import Ctx

STREAM, SHADOW = "traces", "shadow"
_queue: asyncio.Queue = asyncio.Queue(maxsize=10_000)
_dropped = 0


def put(stream: str, event: dict) -> None:
    global _dropped
    try:
        _queue.put_nowait((stream, event))
    except asyncio.QueueFull:
        _dropped += 1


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
        "simulated": bool(ctx.model and ctx.model.provider == "mock"), "purpose": ctx.purpose, "parent_id": ctx.parent_id,
        "input": ctx.body.get("messages"), "output": (output or "")[:20_000]})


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
            async with client().pipeline(transaction=False) as p:
                for stream, e in batch:
                    p.xadd(stream, {"d": json.dumps(e, ensure_ascii=False)}, maxlen=200_000, approximate=True)
                if _dropped:
                    p.incrby("traces:dropped", _dropped)
                await p.execute()
            batch, _dropped = [], 0
        except REDIS_DOWN:
            await asyncio.sleep(1)                     # keep the batch and try again


async def drain(timeout: float = 3) -> None:
    end = time.monotonic() + timeout
    while not _queue.empty() and time.monotonic() < end:
        await asyncio.sleep(0.05)
