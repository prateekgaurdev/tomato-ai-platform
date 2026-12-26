"""Try models in order until one answers. Budget, breaker, retries and chaos all meet here."""
import asyncio
import math
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from ..common.errors import ApiError
from ..common.types import ModelRow, ProviderError, Reservation, Usage
from . import breaker, budget, providers, router
from .context import Ctx

MAX_ATTEMPTS, DEADLINE_S = 4, 60
WAIT_ROUNDS, TRIES_AFTER_WAIT = 4, 2      # so one request never makes more than 12 calls
WAIT_FOR_QUOTA_S = 25          # "try again in 6 seconds" is worth waiting for; "in 10 minutes" is not
REASONING_ROOM = 400           # hidden thinking tokens, so max_tokens=10 still returns visible text


@dataclass
class Opened:
    """A provider that has started answering. Stream: first chunks plus the rest. Otherwise: the whole reply."""
    model: ModelRow
    reservation: Reservation
    response: dict | None = None
    first: list[dict] | None = None
    rest: AsyncIterator[dict] | None = None


def wanted_output(body: dict, m: ModelRow) -> int:
    asked = body.get("max_completion_tokens") or body.get("max_tokens")
    if not asked:
        return budget.DEFAULT_OUTPUT
    return asked + (REASONING_ROOM if m.reasoning and asked < budget.DEFAULT_OUTPUT else 0)


def has_content(chunk: dict) -> bool:
    return any((c.get("delta") or {}).get("content") or (c.get("delta") or {}).get("tool_calls") or c.get("finish_reason")
               for c in chunk.get("choices") or [])


async def _call(m: ModelRow, body: dict, stream: bool) -> Opened:
    p = providers.get(m.provider)
    if not stream:
        return Opened(m, None, response=await p.complete(body, m.name))
    it, first = p.stream(body, m.name), []
    while True:                                                    # hold everything until the first real token
        chunk = await asyncio.wait_for(anext(it), timeout=10)
        first.append(chunk)
        if has_content(chunk):
            return Opened(m, None, first=first, rest=it)


def _scope(ctx: Ctx, provider: str) -> str:
    return f"sim:{ctx.team.team_id}" if provider == "mock" else "global"


async def run(ctx: Ctx, body: dict, *, stream: bool) -> Opened:
    """Return the first provider that starts answering, or raise the error the caller should see."""
    prompt = budget.estimate_prompt(body)
    order = await router.candidates(ctx, prompt)
    if not order:
        raise ApiError(404, "model_not_found", f"Model '{ctx.requested_model}' is not available.", param="model")
    started, tried = time.perf_counter(), 0
    skipped: list[ModelRow] = []
    first_400: ProviderError | None = None
    no_money: ApiError | None = None
    refused_by: set[str] = set()
    limits: set[str] = set()                                       # which of our own daily limits stopped a call
    failing: set[str] = set()                                      # providers that broke during this request
    ready_at: dict[str, float] = {}                                # model -> when its provider will take calls again

    async def attempt(m: ModelRow, gate: str) -> Opened | None:
        nonlocal tried, first_400, no_money
        fake = m.provider in ctx.chaos
        scope = f"chaos:{ctx.team.key_id}" if fake else _scope(ctx, m.provider)
        try:
            res = None if fake else await budget.reserve(ctx.team, m, prompt, wanted_output(body, m))
        except ApiError as e:
            no_money = no_money or e
            await breaker.record(scope, m.provider, None)
            return None
        for again in (False, True):
            if tried >= MAX_ATTEMPTS or time.perf_counter() - started > DEADLINE_S:
                break
            tried += 1
            t = time.perf_counter()
            try:
                if fake:
                    raise ProviderError("server", 503, "forced failure from the X-Tomato-Chaos header")
                await budget.count_call(m.provider, ctx.pool, ctx.team.team_id)
                opened = await _call(m, {**body, "max_completion_tokens": res.max_output}, stream)
            except (TimeoutError, ProviderError, StopAsyncIteration) as e:
                if not isinstance(e, ProviderError):
                    e = ProviderError("timeout", 504, f"{m.provider} did not send a first token in time")
                ms = (time.perf_counter() - t) * 1000
                ctx.provider_ms += ms
                ctx.attempts.append({"provider": m.provider, "model": m.name, "ok": False, "status": e.status, "kind": e.kind,
                                     "error": e.message[:200], "ms": round(ms), "chaos": fake, "gate": gate})
                if e.kind in ("timeout", "connect", "server", "auth"):
                    failing.add(m.provider)
                    await breaker.record(scope, m.provider, False)
                if e.kind == "rate_limit":
                    await router.cool_down(m, e.retry_after)
                    await budget.count_call(m.provider, ctx.pool, ctx.team.team_id, by=-1)      # it did no work for us
                    ready_at[m.name] = time.perf_counter() + e.retry_after
                if e.kind == "bad_request":
                    first_400 = first_400 or e
                    refused_by.add(m.provider)
                if e.kind == "timeout" and res:                    # it may have been working: charge the prompt
                    ctx.cost_micro += await budget.settle(res, Usage(res.prompt, 0, "estimated"), ctx.purpose, ctx.trace_id)
                    return None
                if e.kind not in ("connect", "server") or again or gate == "probe":
                    break
                if await breaker.allow(scope, m.provider) == "no" and not fake:
                    break
                pause = min(1.0, 0.1 * (0.5 + random.random()))     # jitter, so retries do not arrive together
                ctx.provider_ms += pause * 1000
                await asyncio.sleep(pause)
                continue
            except Exception:                                      # a bug of ours must not keep the team's money
                if res:
                    await budget.release(res)
                await breaker.record(scope, m.provider, None)
                raise
            ms = (time.perf_counter() - t) * 1000
            ctx.provider_ms += ms
            ctx.provider_ttft_ms = ms
            ctx.attempts.append({"provider": m.provider, "model": m.name, "ok": True, "status": 200, "ms": round(ms), "gate": gate})
            await breaker.record(scope, m.provider, True)
            if stream and m.provider != "mock":
                await router.observe_latency(m, ms)
            opened.reservation, ctx.model = res, m
            return opened
        if res:
            await budget.release(res)
        await breaker.record(scope, m.provider, None)
        return None

    def skip(m: ModelRow, why: str, ms: float = 0) -> None:
        ctx.attempts.append({"provider": m.provider, "model": m.name, "ok": False, "status": 0, "kind": why, "ms": round(ms), "skipped": True})

    async def try_each(models: list[ModelRow]) -> Opened | None:
        left = list(models)
        while left:
            m = next((x for x in left if x.provider not in failing), left[0])      # a provider that just broke goes last
            left.remove(m)
            if tried >= MAX_ATTEMPTS or len(refused_by) >= 2 or m.provider in refused_by:
                continue
            if m.provider not in ctx.chaos:
                if rest := await router.resting(m):
                    ready_at[m.name] = time.perf_counter() + rest
                    skip(m, "resting")
                    continue
                if why := await budget.no_quota(m.provider, ctx.pool, ctx.team.team_id):
                    limits.add(why)
                    skip(m, why)
                    continue
            gate = "yes" if m.provider in ctx.chaos else await breaker.allow(_scope(ctx, m.provider), m.provider)
            if gate == "no":
                skipped.append(m)
                skip(m, "breaker_open")
            elif opened := await attempt(m, gate):
                return opened
        return None

    if opened := await try_each(order):
        return opened

    # Nobody answered, but some only said "too many requests, come back in a few seconds". Wait and ask again.
    for n in range(WAIT_ROUNDS if ctx.patient else 0):
        now = time.perf_counter()
        pause = max(2.0 ** n - 1, min(ready_at.values(), default=math.inf) - now) + random.random() * 0.5      # each round waits longer
        if now - started + pause > WAIT_FOR_QUOTA_S:
            break
        skip(next(m for m in order if m.name == min(ready_at, key=ready_at.get)), "waiting_for_quota", pause * 1000)
        ctx.provider_ms += pause * 1000
        await asyncio.sleep(pause)
        ready = [m for m in order if ready_at.get(m.name, float("inf")) <= time.perf_counter()]
        for m in ready:
            del ready_at[m.name]
        tried = MAX_ATTEMPTS - TRIES_AFTER_WAIT
        if opened := await try_each(ready):
            return opened

    # Last resort: every provider left is behind an open breaker. One request may test one early.
    for m in skipped if not ctx.pinned else []:
        if tried < MAX_ATTEMPTS and await breaker.allow(_scope(ctx, m.provider), m.provider, force=True) == "probe":
            if opened := await attempt(m, "probe"):
                return opened

    if first_400:
        raise ApiError(400, "provider_rejected_request", f"The provider rejected this request: {first_400.message}")
    if no_money and tried == 0:
        raise no_money
    if "team_share" in limits and tried == 0 and not ready_at:
        raise ApiError(429, "daily_limit_reached", "This team has used its share of today's model calls. It resets at midnight IST.",
                       retry_after=budget.until_midnight())
    raise ApiError(503, "all_providers_failed", "No provider could answer this request. Try again shortly.",
                   retry_after=max(5, round(min(ready_at.values(), default=0) - time.perf_counter())))
