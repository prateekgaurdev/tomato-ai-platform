"""Rate limits and budgets.

Reserve, then settle: before each provider call we hold the most it could cost; afterwards we replace the
hold with the provider's own token counts. A hold that nobody settles within 90 seconds is charged in full.
"""
import datetime as dt
import json
import time
import uuid

from ..common import db, settings
from ..common.errors import ApiError
from ..common.money import cost_micro, rupees
from ..common.redis import client, run_script
from ..common.types import ModelRow, Reservation, TeamConfig, Usage

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DEFAULT_OUTPUT, LEAST_OUTPUT, STALE_S = 1024, 256, 90
HELD, HELD_AGE, CHARGES = "resv", "resv:age", "charges"


def period_key(period: str, now: float) -> str:
    return dt.datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d" if period == "day" else "%Y-%m")


def resets_on(period: str, now: float) -> str:
    d = dt.datetime.fromtimestamp(now, IST).date()
    nxt = d + dt.timedelta(days=1) if period == "day" else (d.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    return nxt.strftime("%d %b %Y, 00:00 IST")


def key(team: TeamConfig, now: float | None = None) -> str:
    return f"bud:{team.team_id}:{period_key(team.period, time.time() if now is None else now)}"


async def check_rpm(team: TeamConfig) -> None:
    ok, wait = await run_script("rpm", [f"rpm:{team.key_id}"], [int(time.time() * 1000), team.rpm, uuid.uuid4().hex])
    if not ok:
        secs = max(1, -(-int(float(wait)) // 1000))
        raise ApiError(429, "rate_limit_exceeded", f"This key allows {team.rpm} requests a minute. Try again in {secs}s.",
                       retry_after=secs)


def estimate_prompt(body: dict) -> int:
    """An upper bound on prompt tokens, without a tokenizer. Non-Latin text costs about a token per character."""
    text = json.dumps([body.get("messages"), body.get("tools"), body.get("response_format")], ensure_ascii=False)
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return ascii_chars // 3 + (len(text) - ascii_chars) + 100


async def _rebuild(team: TeamConfig, now: float) -> None:
    """Redis lost the counter (or this is a new period): count again from the permanent ledger."""
    pk = period_key(team.period, now)
    row = await (await db.pool()).fetchrow(
        "select coalesce(sum(cost_micro),0)::bigint c, coalesce(sum(prompt_tokens+completion_tokens),0)::bigint t "
        "from usage_ledger where team_id=$1::uuid and period_key=$2", team.team_id, pk)
    r, k = client(), key(team, now)
    if await r.hsetnx(k, "spent", row["c"]):
        await r.hset(k, mapping={"tokens": row["t"], "reserved": 0, "rtokens": 0})
    await r.expire(k, 40 * 86400)


def _refusal(team: TeamConfig, which: int, now: float) -> ApiError:
    when = resets_on(team.period, now)
    if which == 1:
        return ApiError(429, "budget_exceeded", f"Team '{team.name}' has used its ₹{rupees(team.budget_micro):g} budget for this "
                        f"{team.period}. It resets on {when}.")
    return ApiError(429, "budget_exceeded", f"Team '{team.name}' has used its {team.budget_tokens:,} token budget for this "
                    f"{team.period}. It resets on {when}.")


async def _run_reserve(team, m: ModelRow, prompt: int, want: int, now: float, rid: str, dry: bool) -> list:
    k = key(team, now)
    args = [-1 if team.budget_micro is None else team.budget_micro, -1 if team.budget_tokens is None else team.budget_tokens,
            prompt, want, min(LEAST_OUTPUT, want), m.in_milli, m.out_milli, rid, now, f"{k}|{team.team_id}|{m.name}", int(dry)]
    out = await run_script("reserve", [k, HELD, HELD_AGE], args)
    if out[0] == -1:
        await _rebuild(team, now)
        out = await run_script("reserve", [k, HELD, HELD_AGE], args)
    return out


async def reserve(team: TeamConfig, m: ModelRow, prompt: int, want: int, now: float | None = None) -> Reservation:
    now = time.time() if now is None else now
    rid = uuid.uuid4().hex
    ok, out, cost = await _run_reserve(team, m, prompt, want, now, rid, False)
    if not ok:
        raise _refusal(team, out, now)
    return Reservation(rid, team.team_id, key(team, now), period_key(team.period, now), m, prompt, out, cost)


async def gate(team: TeamConfig, m: ModelRow, prompt: int, want: int) -> None:
    """Refuse early, even for a cached answer, when the team cannot afford the cheapest call."""
    now = time.time()
    ok, which, _ = await _run_reserve(team, m, prompt, want, now, "-", True)
    if not ok:
        raise _refusal(team, which, now)


async def settle(res: Reservation, usage: Usage | None, purpose: str, trace_id: str, now: float | None = None) -> int:
    """Charge real usage. With no usage from the provider we charge the hold, never zero."""
    now = time.time() if now is None else now
    u = usage or Usage(res.prompt, res.max_output, "estimated")
    cost = cost_micro(res.model.in_milli, res.model.out_milli, u.prompt, u.completion) if usage else res.micro
    charge = {"charge_id": res.id, "trace_id": trace_id, "team_id": res.team_id, "ts": now, "period_key": res.period_key,
              "provider": res.model.provider, "model": res.model.name, "purpose": purpose, "prompt_tokens": u.prompt,
              "completion_tokens": u.completion, "cost_micro": cost, "source": u.source}
    done = await run_script("settle", [res.budget_key, HELD, HELD_AGE, CHARGES],
                            [res.id, cost, u.prompt + u.completion, json.dumps(charge)])
    if done and res.model.provider != "mock":
        day = f"spend:all:{period_key('day', now)}"
        await client().incrby(day, cost)
        await client().expire(day, 3 * 86400)
    return cost if done else 0


async def release(res: Reservation) -> None:
    """The provider refused before doing any work, so nothing is owed."""
    await run_script("settle", [res.budget_key, HELD, HELD_AGE, CHARGES], [res.id, 0, 0, ""])


async def sweep_stale(now: float | None = None) -> int:
    """Charge holds left behind by a crashed process. Run by the worker."""
    now = time.time() if now is None else now
    r, n = client(), 0
    for rid in await r.zrangebyscore(HELD_AGE, "-inf", now - STALE_S, start=0, num=200):
        held = await r.hget(HELD, rid)
        if not held:
            await r.zrem(HELD_AGE, rid)
            continue
        bkey, team_id, model, prompt, out, cost = held.split("|")
        from . import catalog
        m = await catalog.model(model)
        charge = {"charge_id": rid, "trace_id": "unknown", "team_id": team_id, "ts": now, "period_key": bkey.split(":")[2],
                  "provider": m.provider if m else "unknown", "model": model, "purpose": "answer", "prompt_tokens": int(prompt),
                  "completion_tokens": int(out), "cost_micro": int(cost), "source": "estimated"}
        n += await run_script("settle", [bkey, HELD, HELD_AGE, CHARGES], [rid, int(cost), int(prompt) + int(out), json.dumps(charge)])
    return n


async def usage(team: TeamConfig, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    h = await client().hgetall(key(team, now))
    if "spent" not in h:
        await _rebuild(team, now)
        h = await client().hgetall(key(team, now))
    return {k: int(h.get(k, 0)) for k in ("spent", "tokens", "reserved")}


async def provider_has_quota(provider: str, pool: str) -> bool:
    """Our own daily call cap per provider. Demo pages share 40% of it, so they cannot starve real API keys."""
    day, cap = period_key("day", time.time()), settings.PROVIDER_DAILY_CALLS[provider]
    r = client()
    async with r.pipeline(transaction=False) as p:
        p.get(f"cap:{provider}:{day}:all")
        p.get(f"cap:{provider}:{day}:shared")
        p.get(f"spend:all:{day}")
        total, shared, spent = (int(x or 0) for x in await p.execute())
    if provider != "mock" and spent >= settings.PLATFORM_DAILY_CAP_MICRO:
        return False
    return total < cap and (pool != "shared" or shared < cap * settings.SHARED_POOL_PCT // 100)


async def count_call(provider: str, pool: str) -> None:
    day = period_key("day", time.time())
    async with client().pipeline(transaction=False) as p:
        for which in ("all", "shared") if pool == "shared" else ("all",):
            p.incr(f"cap:{provider}:{day}:{which}")
            p.expire(f"cap:{provider}:{day}:{which}", 3 * 86400)
        await p.execute()
