"""Turn a model name into an ordered list of models to try."""
import math
import time

from ..common.redis import client
from ..common.types import ModelRow
from . import breaker, catalog
from .context import Ctx

EXPECTED_OUTPUT = 300          # used only to compare prices
FORGET_S = 600                 # a slow reading fades back to the starting guess over 10 minutes


def pick_route(ctx: Ctx, known: ModelRow | None) -> None:
    name = ctx.requested_model if ctx.requested_model in ctx.team.routes else ctx.team.default_route
    r = ctx.team.routes.get(name) or {"policy": "cheapest", "models": None}
    ctx.route, ctx.policy, ctx.route_models = name, r["policy"], r.get("models")
    if r.get("shadow_model") and r.get("shadow_pct"):
        ctx.shadow = {"model": r["shadow_model"], "pct": r["shadow_pct"]}


async def observe_latency(m: ModelRow, ms: float) -> None:
    """Moving average of time to first token."""
    r, k = client(), f"lat:{m.name}"
    old = await r.hgetall(k)
    ema = float(old["ms"]) * 0.7 + ms * 0.3 if old else ms
    await r.hset(k, mapping={"ms": round(ema, 1), "ts": time.time()})
    await r.expire(k, FORGET_S)


async def cool_down(m: ModelRow, seconds: int) -> None:
    await client().set(f"cool:{m.name}", "1", ex=max(1, seconds))


async def resting(m: ModelRow) -> float:
    """Seconds until this model may be called again after a "too many requests" answer. 0 = now."""
    return max(0, await client().pttl(f"cool:{m.name}")) / 1000


def order(models: list[ModelRow], policy: str, prompt_tokens: int, latency: dict[str, float]) -> list[ModelRow]:
    if policy == "fastest":
        ranked = sorted(models, key=lambda m: latency.get(m.name, m.seed_ms))
    elif policy == "best_quality":
        ranked = sorted(models, key=lambda m: -m.quality)
    else:
        ranked = sorted(models, key=lambda m: prompt_tokens * m.in_milli + EXPECTED_OUTPUT * m.out_milli)
    return spread(ranked)


def spread(ranked: list[ModelRow]) -> list[ModelRow]:
    """Make the second choice a different provider, so one outage never uses up the first two tries."""
    if len(ranked) > 2 and ranked[0].provider == ranked[1].provider:
        other = next((m for m in ranked if m.provider != ranked[0].provider), None)
        if other:
            rest = [m for m in ranked[1:] if m is not other]
            return [ranked[0], other, *rest]
    return ranked


async def candidates(ctx: Ctx, prompt_tokens: int) -> list[ModelRow]:
    everything = await catalog.models()
    known = next((m for m in everything if m.name == (ctx.first_choice or ctx.requested_model)
                  and (m.provider != "mock" or ctx.team.allow_mock)), None)
    if ctx.pinned:
        return [known] if known else []
    real = [m for m in everything if m.provider != "mock" and (not ctx.route_models or m.name in ctx.route_models)]

    async with client().pipeline(transaction=False) as p:
        for m in real:
            p.hgetall(f"lat:{m.name}")
            p.exists(f"cool:{m.name}")
        raw = await p.execute()
    latency, cooling, now = {}, set(), time.time()
    for i, m in enumerate(real):
        seen = raw[2 * i]
        if seen:
            fade = math.exp(-(now - float(seen["ts"])) / (FORGET_S / 3))
            latency[m.name] = m.seed_ms + (float(seen["ms"]) - m.seed_ms) * fade
        if raw[2 * i + 1]:
            cooling.add(m.name)

    ranked = order(real, ctx.policy, prompt_tokens, latency)
    if known:
        ranked = spread([known] + [m for m in ranked if m is not known])
    ranked = [m for m in ranked if m.name not in cooling] + [m for m in ranked if m.name in cooling]

    # A chaos header has its own breaker, private to this key. It may move a provider to the back of the
    # list but never removes one, so a tester can fail each provider in turn and still get answers.
    late = {p for p in ctx.chaos if await breaker.allow(f"chaos:{ctx.team.key_id}", p) == "no"}
    return [m for m in ranked if m.provider not in late] + [m for m in ranked if m.provider in late]
