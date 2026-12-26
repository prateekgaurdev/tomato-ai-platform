"""Small LLM calls the gateway makes for itself: topic checks and cache meaning checks.

They use the normal routing, are charged to the team, and get their own trace linked to the parent request.
"""
import asyncio
import json
import uuid

from ..common.errors import ApiError
from ..common.types import Usage
from . import attempt, budget, trace
from .context import Ctx

_late: set[asyncio.Task] = set()


async def ask_json(ctx: Ctx, purpose: str, system: str, user: str, timeout_s: float) -> dict | None:
    """One JSON object from the cheapest model, or None if it is late, broken or refused."""
    body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0, "max_completion_tokens": 60, "response_format": {"type": "json_object"}}
    simulated = ctx.team.allow_mock and ctx.requested_model.startswith("mock-")       # simulated traffic never costs real calls
    child = Ctx("tr_" + uuid.uuid4().hex[:24], ctx.team, body, purpose=purpose, pool=ctx.pool, parent_id=ctx.trace_id, patient=False,
                chaos=ctx.chaos, requested_model=ctx.requested_model if simulated else "auto", pinned=simulated, redacted=True)

    async def call() -> dict | None:
        try:
            opened = await attempt.run(child, body, stream=False)
            usage = Usage.from_openai(opened.response.get("usage"))
            child.cost_micro += await budget.settle(opened.reservation, usage, purpose, ctx.trace_id)
            if usage:
                child.prompt_tokens, child.completion_tokens = usage.prompt, usage.completion
            text = (opened.response["choices"][0]["message"].get("content") or "").strip()
            trace.emit(child, 200, output=text)
            d = json.loads(text)
            return d if isinstance(d, dict) else None
        except ApiError as e:
            trace.emit(child, e.status, e.code)
        except (ValueError, KeyError, IndexError):
            pass
        return None

    task = asyncio.create_task(call())
    _late.add(task)
    task.add_done_callback(_late.discard)
    done, _ = await asyncio.wait({task}, timeout=timeout_s)      # a late answer still finishes and is charged
    ctx.cost_micro += child.cost_micro
    ctx.provider_ms += child.provider_ms
    return task.result() if done else None
