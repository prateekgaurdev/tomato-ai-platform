"""Every number on the dashboard and in the MCP server. All of it is read from real requests.

Reads use the read-only database role. Simulated traffic (lab, load test) and internal helper calls are left out.
"""
import datetime as dt
import json
import time

from ..common import db, settings
from ..common.redis import client
from ..gateway import breaker
from ..gateway.budget import period_key
from ..gateway.providers import REAL

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
Window = tuple[dt.datetime, dt.datetime]
REALTIME = "ts >= $1 and ts < $2 and not simulated and purpose = 'answer'"
SERVED = "status not between 400 and 499"              # refusals are quick and would flatter the latency


def window(period: str, now: dt.datetime | None = None) -> Window:
    """today and yesterday are calendar days in India."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = dt.timedelta(days=1)
    choices = {"1h": (now - dt.timedelta(hours=1), now), "24h": (now - day, now), "today": (midnight, midnight + day),
               "yesterday": (midnight - day, midnight), "7d": (midnight - 6 * day, midnight + day), "30d": (midnight - 29 * day, midnight + day)}
    if period not in choices:
        raise ValueError(f"period must be one of: {', '.join(choices)}")
    return choices[period]


async def rows(sql: str, *args) -> list[dict]:
    return [dict(r) for r in await (await db.pool(settings.DATABASE_URL_RO)).fetch(sql, *args)]


async def totals(w: Window) -> dict:
    r = (await rows(f"""
        select count(*) requests, count(*) filter (where status >= 500) errors, count(*) filter (where status between 400 and 499) refused,
          coalesce(percentile_cont(0.5) within group (order by latency_ms) filter (where {SERVED}), 0)::int p50_ms,
          coalesce(percentile_cont(0.95) within group (order by latency_ms) filter (where {SERVED}), 0)::int p95_ms,
          coalesce(percentile_cont(0.5) within group (order by overhead_ms) filter (where {SERVED}), 0)::float8 overhead_p50_ms,
          coalesce(percentile_cont(0.95) within group (order by overhead_ms) filter (where {SERVED}), 0)::float8 overhead_p95_ms,
          count(*) filter (where cache_status = 'hit') cache_hits, count(*) filter (where cache_status in ('hit','miss')) cache_lookups,
          count(*) filter (where fallback) fallbacks, count(*) filter (where redactions <> '{{}}') redacted
        from traces where {REALTIME}""", *w))[0]
    r["spend_micro"] = (await rows("select coalesce(sum(cost_micro),0)::bigint m from usage_ledger where ts >= $1 and ts < $2 and provider <> 'mock'", *w))[0]["m"]
    return r


async def spend_by_team(w: Window) -> list[dict]:
    return await rows("""
        select case when t.kind = 'lab' or t.id is null then 'Lab runs' else t.name end team, coalesce(t.kind, 'lab') kind, sum(l.cost_micro)::bigint spend_micro,
               sum(l.prompt_tokens + l.completion_tokens)::bigint tokens, count(distinct l.trace_id) requests
        from usage_ledger l left join teams t on t.id = l.team_id where l.ts >= $1 and l.ts < $2 and l.provider <> 'mock'
        group by 1, 2 order by spend_micro desc, team""", *w)


async def series(w: Window) -> dict:
    """Requests, errors, latency and spend over time, with empty buckets filled in."""
    unit = "hour" if w[1] - w[0] <= dt.timedelta(days=2) else "day"
    end = min(w[1], dt.datetime.now(IST))
    pts = await rows(f"""
        with b as (select generate_series(date_trunc('{unit}', $1::timestamptz, 'Asia/Kolkata'), $3::timestamptz, interval '1 {unit}') t),
        x as (select date_trunc('{unit}', ts, 'Asia/Kolkata') t, count(*) n, count(*) filter (where status >= 500) e,
                percentile_cont(0.5) within group (order by latency_ms) filter (where {SERVED}) p50,
                percentile_cont(0.95) within group (order by latency_ms) filter (where {SERVED}) p95
              from traces where {REALTIME} group by 1),
        s as (select date_trunc('{unit}', ts, 'Asia/Kolkata') t, sum(cost_micro)::bigint m from usage_ledger
              where ts >= $1 and ts < $2 and provider <> 'mock' group by 1)
        select b.t, coalesce(x.n,0) requests, coalesce(x.e,0) errors, x.p50::int p50_ms, x.p95::int p95_ms, coalesce(s.m,0) spend_micro
        from b left join x using (t) left join s using (t) order by b.t""", *w, end)
    return {"unit": unit, "points": [{**p, "t": p["t"].astimezone(IST).isoformat()} for p in pts]}


async def by_model(w: Window) -> list[dict]:
    return await rows(f"""
        select model, provider, count(*) requests, percentile_cont(0.5) within group (order by latency_ms)::int p50_ms,
               percentile_cont(0.95) within group (order by latency_ms)::int p95_ms, coalesce(percentile_cont(0.5) within group (order by ttft_ms), 0)::int ttft_ms,
               sum(cost_micro)::bigint spend_micro, sum(prompt_tokens + completion_tokens)::bigint tokens
        from traces where {REALTIME} and model is not null and status = 200 group by 1, 2 order by requests desc""", *w)


async def cache_stats(w: Window) -> dict:
    r = await rows(f"select coalesce(cache_status,'bypass') status, regexp_replace(coalesce(cache_reason,''), ' \\(.*', '') reason, count(*) n "
                   f"from traces where {REALTIME} and status = 200 group by 1, 2 order by n desc", *w)
    n = {s: sum(x["n"] for x in r if x["status"] == s) for s in ("hit", "miss", "bypass")}
    return {**n, "hit_rate": round(n["hit"] / (n["hit"] + n["miss"]), 4) if n["hit"] + n["miss"] else None, "reasons": r}


async def provider_health() -> list[dict]:
    """Breaker state now, plus how each provider's calls went in the last hour."""
    seen = {r["provider"]: r for r in await rows("""
        select a->>'provider' provider, count(*) calls, count(*) filter (where not (a->>'ok')::boolean) failures,
               coalesce(percentile_cont(0.5) within group (order by (a->>'ms')::float) filter (where (a->>'ok')::boolean), 0)::int p50_ms
        from traces, jsonb_array_elements(attempts) a
        where ts > now() - interval '1 hour' and not coalesce((a->>'skipped')::boolean, false) and not coalesce((a->>'chaos')::boolean, false) group by 1""")}
    r, day, out = client(), period_key("day", time.time()), []
    log = [json.loads(x) for x in await r.lrange("brklog", 0, 19)]
    for name in REAL:
        st, s = await breaker.state("global", name), seen.get(name, {})
        used, shared = [int(await r.get(f"cap:{name}:{day}:{k}") or 0) for k in ("all", "shared")]
        out.append({"name": name, "breaker": st["state"], "retry_in_s": st["retry_in_s"], "calls_1h": s.get("calls", 0),
                    "failures_1h": s.get("failures", 0), "p50_ms": s.get("p50_ms", 0), "calls_today": used, "shared_today": shared,
                    "daily_cap": settings.PROVIDER_DAILY_CALLS[name], "events": [e for e in log if e["provider"] == name][:5]})
    return out


async def pipeline() -> dict:
    r = client()
    return {"dropped_traces": int(await r.get("traces:dropped") or 0), "dead_letters": await r.xlen("dead"),
            "waiting_traces": await r.xlen("traces"), "waiting_charges": await r.xlen("charges"), "open_holds": await r.zcard("resv:age")}


async def recent_errors(w: Window, limit: int = 20) -> list[dict]:
    r = await rows("""select x.trace_id, x.ts, coalesce(t.name,'deleted team') team, x.status, x.error_code, x.provider, x.model, x.attempts
                      from traces x left join teams t on t.id = x.team_id where x.ts >= $1 and x.ts < $2 and x.status >= 400 and not x.simulated
                      order by x.ts desc limit $3""", *w, limit)
    return [{**x, "ts": x["ts"].astimezone(IST).isoformat(timespec="seconds"),
             "attempts": [f"{a['provider']}: {a.get('kind') or 'ok'}" for a in x["attempts"]]} for x in r]


async def team_usage(team: str, w: Window) -> dict | None:
    t = await rows("select id, name, budget_micro, budget_tokens, period, rpm from teams where id::text = $1 or lower(name) = lower($1) limit 1", team)
    if not t:
        return None
    t = t[0]
    u = (await rows("""select coalesce(sum(cost_micro),0)::bigint spend_micro, coalesce(sum(prompt_tokens+completion_tokens),0)::bigint tokens,
                       count(distinct trace_id) requests from usage_ledger where team_id=$1 and ts >= $2 and ts < $3""", t["id"], *w))[0]
    m = await rows("""select model, sum(cost_micro)::bigint spend_micro, count(*) calls from usage_ledger
                      where team_id=$1 and ts >= $2 and ts < $3 group by 1 order by 2 desc""", t["id"], *w)
    return {**{k: v for k, v in t.items() if k != "id"}, **u, "models": m}


async def trace(trace_id: str) -> dict | None:
    r = await rows("select x.*, coalesce(t.name,'deleted team') team, t.kind, t.owner from traces x left join teams t on t.id = x.team_id where trace_id=$1", trace_id)
    return {k: v.isoformat() if isinstance(v, dt.datetime) else str(v) if k in ("team_id", "key_id", "experiment_id") and v else v
            for k, v in r[0].items()} if r else None


async def experiment_results(exp_id: str) -> dict:
    r = await rows("""select x.arm, count(*) requests, count(*) filter (where x.status >= 500) errors,
                        coalesce(percentile_cont(0.95) within group (order by x.latency_ms), 0)::int p95_ms,
                        coalesce(avg(x.cost_micro), 0)::float8 micro_per_request, avg((f.score = 1)::int)::float8 thumbs_up_rate, count(f.score) votes
                      from traces x left join feedback f using (trace_id) where x.experiment_id = $1::uuid group by 1""", exp_id)
    empty = {"requests": 0, "errors": 0, "p95_ms": 0, "micro_per_request": 0.0, "thumbs_up_rate": None, "votes": 0}
    return {a: next(({k: v for k, v in x.items() if k != "arm"} for x in r if x["arm"] == a), empty) for a in ("A", "B")}


async def shadow_report() -> list[dict]:
    return await rows("""select coalesce(t.name,'deleted team') team, s.route, s.primary_model, s.shadow_model, count(*) n, count(s.error) errors,
                           avg(s.primary_ms)::int primary_ms, avg(s.shadow_ms) filter (where s.error is null)::int shadow_ms,
                           avg(s.primary_cost)::float8 primary_micro, (avg(s.shadow_cost) filter (where s.error is null))::float8 shadow_micro,
                           avg(s.agreement)::float8 agreement
                         from shadow_results s left join teams t on t.id = s.team_id group by 1,2,3,4 order by n desc limit 50""")
