"""The dashboard's API. Every change is checked against the caller's role and written to the audit log."""
import json
import uuid

import asyncpg
from fastapi import APIRouter, Depends, Request, Response

from ..agent import ledger
from ..agent.tools import rs
from ..common import db, settings
from ..common.config_store import add_key, create_team, publish_team, team_by_id
from ..common.errors import ApiError
from ..common.money import MICRO
from ..common.sample import add_sample
from ..common.text import read_json
from ..evals import gate
from ..evals.runner import start_run
from ..evals.scoring import summarise
from ..gateway import budget, catalog
from ..gateway.prompts import VAR, publish_prompt
from . import ask, metrics
from .auth import COOKIE, User, admin_only, current, login
from .platform_tools import OPEN_TEXT
from .ratelimit import per_ip

router = APIRouter(prefix="/api/admin")
JUDGE_TEAMS, JUDGE_BUDGET, JUDGE_RPM = 3, 20 * MICRO, 60
Me = Depends(current)


async def _json(request: Request) -> dict:
    try:
        d = read_json(await request.body())
    except ValueError:
        d = None
    if not isinstance(d, dict):
        raise ApiError(400, "invalid_request", "Send a JSON object.")
    return d


async def _log(u: User, action: str, target: str, **detail) -> None:
    await (await db.pool()).execute("insert into audit_log (actor, action, target, detail) values ($1,$2,$3,$4)",
                                    u.role if u.is_admin else f"judge {u.sid[:6]}", action, target, detail)


def _uuid(v) -> str:
    try:
        return str(uuid.UUID(str(v)))
    except ValueError:
        raise ApiError(404, "not_found", "Not found.") from None


async def _editable(u: User, team_id) -> asyncpg.Record:
    """The team, if this user may change it."""
    t = await (await db.pool()).fetchrow("select * from teams where id=$1::uuid", _uuid(team_id))
    if t is None:
        raise ApiError(404, "not_found", "No such team.")
    if not u.is_admin and t["owner"] != u.sid:
        raise ApiError(403, "not_your_team", "You can change only the teams you created.")
    return t


def _int(d: dict, k: str, low: int, high: int):
    v = d[k]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
        raise ApiError(400, "invalid_request", f"'{k}' must be between {low:,} and {high:,}.", param=k)
    return int(v)


def _settings(u: User, d: dict) -> dict:
    """Check the editable team fields and turn them into columns. A judge's limits are capped, not refused."""
    out: dict = {}
    if "budget_inr" in d:
        v = d["budget_inr"]
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1_000_000):
            raise ApiError(400, "invalid_request", "'budget_inr' must be between 0 and 1,000,000.", param="budget_inr")
        out["budget_micro"] = None if v is None else round(v * MICRO)
        if not u.is_admin:
            out["budget_micro"] = min(JUDGE_BUDGET, JUDGE_BUDGET if v is None else out["budget_micro"])
    if "budget_tokens" in d:
        out["budget_tokens"] = None if d["budget_tokens"] is None else _int(d, "budget_tokens", 0, 10**12)
    if "rpm" in d:
        out["rpm"] = min(_int(d, "rpm", 1, 100_000), 100_000 if u.is_admin else JUDGE_RPM)
    if "cache_ttl_s" in d:
        out["cache_ttl_s"] = _int(d, "cache_ttl_s", 10, 30 * 86400)
    if "cache_enabled" in d:
        out["cache_enabled"] = bool(d["cache_enabled"])
    if "cache_threshold" in d:
        v = d["cache_threshold"]
        if not isinstance(v, (int, float)) or not 0.5 <= v <= 1:
            raise ApiError(400, "invalid_request", "'cache_threshold' must be between 0.5 and 1.", param="cache_threshold")
        out["cache_threshold"] = float(v)
    if "period" in d:
        if d["period"] not in ("day", "month"):
            raise ApiError(400, "invalid_request", "'period' must be day or month.", param="period")
        out["period"] = d["period"]
    if "blocked_topics" in d:
        t = d["blocked_topics"]
        if not isinstance(t, list) or not all(isinstance(x, str) for x in t):
            raise ApiError(400, "invalid_request", "'blocked_topics' must be a list of text.", param="blocked_topics")
        out["blocked_topics"] = [x.strip()[:80] for x in t if x.strip()][:20]
    return out


# Session -------------------------------------------------------------------------------------

@router.post("/login")
async def do_login(request: Request, response: Response):
    await per_ip(request, "login", 20, 600)
    d = await _json(request)
    u = login(str(d.get("role")), str(d.get("password")), response)
    return {"role": u.role, "csrf": u.csrf}


@router.post("/logout")
async def logout(response: Response, u: User = Me):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/me")
async def me(u: User = Me):
    return {"role": u.role, "csrf": u.csrf, "usd_inr": settings.USD_INR, "providers": ["groq", "gemini"], "public_url": settings.PUBLIC_URL,
            "mcp_token": settings.MCP_TOKEN}


# Overview and traces -------------------------------------------------------------------------

def _window(period: str):
    try:
        return metrics.window(period)
    except ValueError as e:
        raise ApiError(400, "invalid_request", str(e), param="period") from None


@router.get("/overview")
async def overview(period: str = "today", u: User = Me):
    w = _window(period)
    return {"period": period, "totals": await metrics.totals(w), "spend_by_team": (await metrics.spend_by_team(w))[:200], "series": await metrics.series(w),
            "models": await metrics.by_model(w), "providers": await metrics.provider_health(), "cache": await metrics.cache_stats(w),
            "pipeline": await metrics.pipeline(), "errors": await metrics.recent_errors(w, 6)}


@router.get("/traces")
async def traces(period: str = "24h", team: str = "", status: str = "", provider: str = "", cache: str = "", simulated: bool = False,
                 purpose: str = "answer", limit: int = 60, u: User = Me):
    w = _window(period)
    r = await metrics.rows("""
        select x.trace_id, x.ts, coalesce(t.name,'deleted team') team, x.route, x.provider, x.model, x.status, x.error_code, x.fallback, x.latency_ms,
               x.ttft_ms, x.overhead_ms, x.cost_micro, x.prompt_tokens + x.completion_tokens tokens, x.cache_status, x.cache_reason, x.redactions,
               x.arm, x.chaos, x.simulated, x.stream, x.purpose, x.prompt_version
        from traces x left join teams t on t.id = x.team_id
        where x.ts >= $1 and x.ts < $2 and ($3 = '' or x.team_id::text = $3) and ($4 = '' or x.provider = $4) and ($5 = '' or x.cache_status = $5)
          and ($6 = '' or ($6 = 'ok' and x.status < 400) or ($6 = 'refused' and x.status between 400 and 499) or ($6 = 'failed' and x.status >= 500))
          and ($7 or not x.simulated) and ($8 = 'all' or x.purpose = $8) order by x.ts desc limit $9""",
                           *w, team, provider, cache, status, simulated, purpose, max(1, min(limit, 200)))
    return {"traces": [{**x, "ts": x["ts"].isoformat()} for x in r]}


@router.get("/traces/{trace_id}")
async def one_trace(trace_id: str, u: User = Me):
    t = await metrics.trace(trace_id)
    if t is None:
        raise ApiError(404, "not_found", "No trace with this ID yet. New ones take about a second to arrive.")
    kind, owner = t.pop("kind"), t.pop("owner")
    t["text_hidden"] = not (u.is_admin or kind in OPEN_TEXT or (owner and owner == u.sid))
    if t["text_hidden"]:
        t["input"] = t["output"] = None
    charges = await metrics.rows("select charge_id, purpose, provider, model, prompt_tokens, completion_tokens, cost_micro, source from usage_ledger "
                                 "where trace_id=$1 order by ts", trace_id)
    children = await metrics.rows("select trace_id, purpose, provider, model, status, latency_ms, cost_micro from traces where parent_id=$1 order by ts", trace_id)
    return {"trace": t, "charges": charges, "children": children}


@router.post("/ask")
async def ask_platform(request: Request, u: User = Me):
    await per_ip(request, "ask", 60, 3600)
    q = (await _json(request)).get("question")
    if not isinstance(q, str) or not q.strip() or len(q) > 500:
        raise ApiError(400, "invalid_request", "Ask a question of up to 500 characters.", param="question")
    return await ask.answer(q.strip())


# Teams, keys and routes ----------------------------------------------------------------------

async def _team_view(u: User, t) -> dict:
    cfg = await team_by_id(str(t["id"]))
    used = await budget.usage(cfg) if cfg else {}
    keep = ("name kind rpm budget_micro budget_tokens period cache_enabled cache_threshold cache_ttl_s blocked_topics default_route pool").split()
    return {"id": str(t["id"]), **{k: t[k] for k in keep}, "cache_threshold": round(t["cache_threshold"], 3), "can_edit": u.is_admin or t["owner"] == u.sid, "used": used,
            "expires_at": t["expires_at"].isoformat() if t["expires_at"] else None}


@router.get("/teams")
async def teams(u: User = Me):
    p = await db.pool()
    ts = await p.fetch("""select * from teams where kind <> 'lab' and (kind <> 'eval' or created_at > now() - interval '2 days')
                          order by (owner = $1) desc nulls last, kind = 'eval', created_at desc limit 80""", u.sid)
    ids = [t["id"] for t in ts]
    keys = await p.fetch("select id::text, team_id, label, prefix, created_at from api_keys where team_id = any($1::uuid[]) and revoked_at is null order by created_at", ids)
    routes = await p.fetch("select * from routes where team_id = any($1::uuid[]) order by name", ids)
    return {"teams": [{**await _team_view(u, t), "keys": [{"id": k["id"], "label": k["label"], "prefix": k["prefix"]} for k in keys if k["team_id"] == t["id"]],
                       "routes": [{k: r[k] for k in ("name", "policy", "models", "shadow_model", "shadow_pct")} for r in routes if r["team_id"] == t["id"]]} for t in ts]}


@router.post("/teams")
async def new_team(request: Request, u: User = Me):
    d = await _json(request)
    name = str(d.get("name") or "").strip()[:60]
    if not name:
        raise ApiError(400, "invalid_request", "A team needs a name.", param="name")
    s = _settings(u, {"budget_inr": 20, "rpm": 60, **{k: v for k, v in d.items() if k in ("budget_inr", "budget_tokens", "rpm", "period", "blocked_topics")}})
    extra: dict = {}
    if not u.is_admin:
        if await (await db.pool()).fetchval("select count(*) from teams where owner=$1", u.sid) >= JUDGE_TEAMS:
            raise ApiError(403, "team_limit", f"A judge login can create {JUDGE_TEAMS} teams.")
        extra = {"owner": u.sid, "expires_days": 7, "kind": "judge"}
    key = await create_team(name, **s, **extra)
    from ..common.config_store import team_by_key
    team_id = (await team_by_key(key)).team_id
    if d.get("with_sample"):
        await add_sample(team_id)
    await _log(u, "create team", name, team_id=team_id)
    return {"team_id": team_id, "api_key": key}


@router.patch("/teams/{team_id}")
async def edit_team(team_id: str, request: Request, u: User = Me):
    t, s = await _editable(u, team_id), _settings(u, await _json(request))
    p = await db.pool()
    if s:
        t = await p.fetchrow(f"update teams set {', '.join(f'{k}=${i}' for i, k in enumerate(s, 2))} where id=$1 returning *", t["id"], *s.values())
        await publish_team(str(t["id"]))
        await _log(u, "change team", t["name"], **s)
    return await _team_view(u, t)


@router.post("/teams/{team_id}/keys")
async def new_key(team_id: str, request: Request, u: User = Me):
    t, d = await _editable(u, team_id), await _json(request)
    p = await db.pool()
    if await p.fetchval("select count(*) from api_keys where team_id=$1 and revoked_at is null", t["id"]) >= 10:
        raise ApiError(400, "key_limit", "A team can have 10 active keys. Revoke one first.")
    raw = await add_key(str(t["id"]), str(d.get("label") or "key")[:40])
    kid = await p.fetchval("select id::text from api_keys where team_id=$1 order by created_at desc limit 1", t["id"])
    await _log(u, "create key", t["name"], prefix=raw[:10])
    return {"key_id": kid, "api_key": raw}


@router.delete("/keys/{key_id}")
async def revoke(key_id: str, u: User = Me):
    p = await db.pool()
    k = await p.fetchrow("select team_id, prefix, key_hash from api_keys where id=$1::uuid", _uuid(key_id))
    if k is None:
        raise ApiError(404, "not_found", "No such key.")
    t = await _editable(u, k["team_id"])
    await p.execute("update api_keys set revoked_at=now() where id=$1::uuid", key_id)
    await publish_team(str(t["id"]))
    await _log(u, "revoke key", t["name"], prefix=k["prefix"])
    return {"ok": True}


@router.patch("/teams/{team_id}/routes/{name}")
async def edit_route(team_id: str, name: str, request: Request, u: User = Me):
    t, d = await _editable(u, team_id), await _json(request)
    p = await db.pool()
    r = await p.fetchrow("select * from routes where team_id=$1 and name=$2", t["id"], name)
    policy, pct = d.get("policy", r["policy"] if r else None), d.get("shadow_pct", r["shadow_pct"] if r else 0)
    model = d.get("shadow_model", r["shadow_model"] if r else None) or None
    if policy not in ("cheapest", "fastest", "best_quality"):
        raise ApiError(400, "invalid_request", "'policy' must be cheapest, fastest or best_quality.", param="policy")
    if not isinstance(pct, int) or not 0 <= pct <= 100 or not name.replace("-", "").replace("_", "").isalnum() or len(name) > 40:
        raise ApiError(400, "invalid_request", "Check the route name and the shadow percentage.")
    if model and await catalog.model(model) is None:
        raise ApiError(400, "invalid_request", "Unknown shadow model.", param="shadow_model")
    await p.execute("""insert into routes (team_id, name, policy, shadow_model, shadow_pct) values ($1,$2,$3,$4,$5)
                       on conflict (team_id, name) do update set policy=$3, shadow_model=$4, shadow_pct=$5""", t["id"], name, policy, model, pct)
    await publish_team(str(t["id"]))
    await _log(u, "change route", f"{t['name']} / {name}", policy=policy, shadow_model=model, shadow_pct=pct)
    return {"name": name, "policy": policy, "shadow_model": model, "shadow_pct": pct}


# Models --------------------------------------------------------------------------------------

@router.get("/models")
async def models(u: User = Me):
    r = await metrics.rows("select name, provider, in_usd::float8, out_usd::float8, quality, seed_ms, enabled, price_source, price_date::text from models where provider <> 'mock' order by provider, name")
    return {"models": r, "usd_inr": settings.USD_INR}


@router.patch("/models/{name:path}")
async def edit_model(name: str, request: Request, u: User = Me):
    admin_only(u)
    d = await _json(request)
    if "quality" in d:
        n = await (await db.pool()).execute("update models set quality=$2 where name=$1 and provider <> 'mock'", name, _int(d, "quality", 0, 100))
        if n.endswith(" 0"):
            raise ApiError(404, "not_found", "No such model.")
        await catalog.publish()
        await _log(u, "change model", name, quality=d["quality"])
    return {"ok": True}


# Prompts, evals and experiments --------------------------------------------------------------

@router.get("/prompts")
async def prompts(team_id: str = "", u: User = Me):
    p = await db.pool()
    team = _uuid(team_id) if team_id else None
    ps = await p.fetch("""select p.id, p.team_id::text, p.name, p.live_version, t.name team, t.owner from prompts p join teams t on t.id = p.team_id
                          where $1::uuid is null or p.team_id = $1::uuid order by (t.owner = $2) desc nulls last, t.created_at""", team, u.sid)
    out = []
    for x in ps[:20]:
        vs = await p.fetch("select version, template, note, was_live, created_at from prompt_versions where prompt_id=$1 order by version", x["id"])
        checks = {v["version"]: await gate.can_promote(x["id"], v["version"]) for v in vs}
        out.append({"id": str(x["id"]), "team_id": x["team_id"], "team": x["team"], "name": x["name"], "live_version": x["live_version"],
                    "can_edit": u.is_admin or x["owner"] == u.sid, "versions": [{"version": v["version"], "template": v["template"], "note": v["note"],
                    "variables": sorted(set(VAR.findall(v["template"]))), "allowed": checks[v["version"]][0], "why": checks[v["version"]][1]} for v in vs]})
    ds = await p.fetch("""select d.id::text, d.team_id::text, d.name, d.labels, (select jsonb_agg(jsonb_build_object('variables', i.variables, 'expected', i.expected)
                            order by i.position) from dataset_items i where i.dataset_id = d.id) items from datasets d where $1::uuid is null or d.team_id = $1::uuid""", team)
    return {"prompts": out, "datasets": [dict(d) for d in ds]}


@router.post("/prompts")
async def new_version(request: Request, u: User = Me):
    d = await _json(request)
    t, name, template = await _editable(u, d.get("team_id")), str(d.get("name") or "").strip()[:60], d.get("template")
    if not name or not isinstance(template, str) or not template.strip() or len(template) > 20_000:
        raise ApiError(400, "invalid_request", "A prompt needs a name and a template of up to 20,000 characters.")
    p = await db.pool()
    async with p.acquire() as c, c.transaction():
        pid = await c.fetchval("insert into prompts (team_id, name) values ($1,$2) on conflict (team_id, name) do update set name=$2 returning id", t["id"], name)
        await c.fetchval("select 1 from prompts where id=$1 for update", pid)
        v = await c.fetchval("""insert into prompt_versions (prompt_id, version, template, variables, note)
                                select $1, coalesce(max(version),0)+1, $2, $3, $4 from prompt_versions where prompt_id=$1 returning version""",
                             pid, template, sorted(set(VAR.findall(template))), str(d.get("note") or "")[:200])
    await publish_prompt(str(t["id"]), name)
    await _log(u, "new prompt version", f"{t['name']} / {name}", version=v)
    return {"prompt_id": str(pid), "version": v}


async def _prompt(u: User, prompt_id) -> asyncpg.Record:
    r = await (await db.pool()).fetchrow("select * from prompts where id=$1::uuid", _uuid(prompt_id))
    if r is None:
        raise ApiError(404, "not_found", "No such prompt.")
    await _editable(u, r["team_id"])
    return r


@router.post("/prompts/{prompt_id}/promote")
async def promote(prompt_id: str, request: Request, u: User = Me):
    d, pr = await _json(request), await _prompt(u, prompt_id)
    if d.get("override_reason"):
        admin_only(u)
    return {"message": await gate.promote(pr["id"], _int(d, "version", 1, 10**6) if "version" in d else 0, u.role, d.get("override_reason"))}


@router.get("/evals")
async def evals(u: User = Me):
    r = await (await db.pool()).fetch("""
        select r.id::text, r.status, r.versions, r.models, r.created_at, r.finished_at, r.error, p.name prompt, p.id::text prompt_id, t.name team,
          (select count(*) from eval_results e where e.run_id = r.id) done,
          cardinality(r.versions) * cardinality(r.models) * (select count(*) from dataset_items i where i.dataset_id = r.dataset_id) total
        from eval_runs r join prompts p on p.id = r.prompt_id join teams t on t.id = r.team_id order by (t.owner = $1) desc nulls last, r.created_at desc limit 30""", u.sid)
    return {"runs": [{**dict(x), "created_at": x["created_at"].isoformat(), "finished_at": x["finished_at"].isoformat() if x["finished_at"] else None} for x in r]}


@router.post("/evals")
async def run_eval(request: Request, u: User = Me):
    d = await _json(request)
    pr, p = await _prompt(u, d.get("prompt_id")), await db.pool()
    versions, names = d.get("versions"), d.get("models")
    if not (isinstance(versions, list) and versions and all(type(v) is int for v in versions) and isinstance(names, list) and names):
        raise ApiError(400, "invalid_request", "Choose at least one version and one model.")
    versions, names = sorted(set(versions)), sorted(set(map(str, names)))
    n = await p.fetchval("select count(*) from dataset_items i join datasets d on d.id=i.dataset_id where d.id=$1::uuid and d.team_id=$2", _uuid(d.get("dataset_id")), pr["team_id"])
    have = {r["version"] for r in await p.fetch("select version from prompt_versions where prompt_id=$1", pr["id"])}
    if not n or not set(versions) <= have or any(m is None or m.provider == "mock" for m in [await catalog.model(x) for x in names]):
        raise ApiError(400, "invalid_request", "Unknown dataset, version or model.")
    if n * len(versions) * len(names) > 150:
        raise ApiError(400, "too_large", "One run can make at most 150 calls.")
    if not u.is_admin and await p.fetchval("select count(*) from eval_runs where team_id=$1 and created_at > now() - interval '1 day'", pr["team_id"]) >= 3:
        raise ApiError(429, "eval_limit", "A judge team can start 3 eval runs a day.", retry_after=3600)
    rid = await start_run(str(pr["team_id"]), pr["id"], uuid.UUID(d["dataset_id"]), versions, names)
    await _log(u, "start eval", pr["name"], versions=versions, models=names)
    return {"run_id": str(rid)}


@router.get("/evals/{run_id}")
async def eval_run(run_id: str, u: User = Me):
    p = await db.pool()
    r = await p.fetchrow("""select r.*, p.name prompt, p.live_version, (select count(*) from dataset_items i where i.dataset_id=r.dataset_id) n
                            from eval_runs r join prompts p on p.id=r.prompt_id where r.id=$1::uuid""", _uuid(run_id))
    if r is None:
        raise ApiError(404, "not_found", "No such run.")
    rows = [dict(x) for x in await p.fetch("""select e.version, e.model, e.output, e.correct, e.latency_ms, e.cost_micro, e.trace_id, e.error, i.position, i.expected, i.variables
                                              from eval_results e join dataset_items i on i.id=e.item_id where e.run_id=$1 order by i.position, e.version, e.model""", r["id"])]
    return {"run": {"id": str(r["id"]), "status": r["status"], "prompt": r["prompt"], "versions": r["versions"], "models": r["models"], "live_version": r["live_version"],
                    "done": len(rows), "total": r["n"] * len(r["versions"]) * len(r["models"]), "error": r["error"]}, "summary": summarise(rows), "results": rows}


@router.get("/experiments")
async def experiments(u: User = Me):
    r = await (await db.pool()).fetch("""select e.id::text, e.route, e.name, e.split, e.arm_a, e.arm_b, e.active, e.created_at, t.name team, t.id::text team_id, t.owner
                                         from experiments e join teams t on t.id=e.team_id order by e.active desc, e.created_at desc limit 30""")
    return {"experiments": [{**{k: v for k, v in dict(x).items() if k not in ("owner", "created_at")}, "can_edit": u.is_admin or x["owner"] == u.sid,
                             "results": await metrics.experiment_results(x["id"])} for x in r]}


@router.post("/experiments")
async def new_experiment(request: Request, u: User = Me):
    d = await _json(request)
    t, p, route = await _editable(u, d.get("team_id")), await db.pool(), str(d.get("route") or "default")
    if not await p.fetchval("select 1 from routes where team_id=$1 and name=$2", t["id"], route):
        raise ApiError(400, "invalid_request", "This team has no such route.", param="route")
    arms = []
    for k in ("arm_a", "arm_b"):
        a = d.get(k) if isinstance(d.get(k), dict) else {}
        m, v = a.get("model") or None, a.get("prompt_version") or None
        if m and ((x := await catalog.model(str(m))) is None or x.provider == "mock"):
            raise ApiError(400, "invalid_request", "Unknown model.", param=k)
        if v is not None:                                       # an arm may only use a version that earned its place
            for pr in await p.fetch("select id, name, live_version from prompts where team_id=$1", t["id"]):
                ok, why = await gate.can_promote(pr["id"], int(v))
                if not ok and pr["live_version"] != int(v):
                    raise ApiError(409, "gate_refused", f"'{pr['name']}' version {v} cannot be used in a test yet. {why}")
        arms.append({"model": m, "prompt_version": int(v) if v else None})
    split = _int(d, "split", 0, 100) if "split" in d else 50
    if await p.fetchval("select 1 from experiments where team_id=$1 and route=$2 and active", t["id"], route):
        raise ApiError(409, "already_running", "This route already has a running experiment. Stop it first.")
    eid = await p.fetchval("insert into experiments (team_id, route, name, split, arm_a, arm_b) values ($1,$2,$3,$4,$5,$6) returning id::text",
                           t["id"], route, str(d.get("name") or "A/B test")[:60], split, *arms)
    await publish_team(str(t["id"]))
    await _log(u, "start experiment", f"{t['name']} / {route}", split=split, arm_a=arms[0], arm_b=arms[1])
    return {"id": eid}


@router.post("/experiments/{exp_id}/stop")
async def stop_experiment(exp_id: str, u: User = Me):
    p = await db.pool()
    e = await p.fetchrow("select * from experiments where id=$1::uuid", _uuid(exp_id))
    if e is None:
        raise ApiError(404, "not_found", "No such experiment.")
    t = await _editable(u, e["team_id"])
    await p.execute("update experiments set active=false where id=$1", e["id"])
    await publish_team(str(t["id"]))
    await _log(u, "stop experiment", f"{t['name']} / {e['route']}")
    return {"ok": True}


@router.get("/shadow")
async def shadow(u: User = Me):
    return {"rows": await metrics.shadow_report()}


# Refund reviews and audit --------------------------------------------------------------------

@router.get("/reviews")
async def reviews(u: User = Me):
    p = await db.pool()
    r = await p.fetch("""select r.id::text, r.order_id, r.reason, r.amount_paise, r.status, r.why, r.created_at, r.reviewed_by, c.name customer, o.restaurant,
                           (select coalesce(array_agg(oi.name), '{}') from shop.refund_items i join shop.order_items oi using (order_id, line) where i.refund_id=r.id) items
                         from shop.refunds r join shop.customers c on c.id=r.customer_id join shop.orders o on o.id=r.order_id
                         where r.status='pending_review' or r.reviewed_by is not null order by r.status='pending_review' desc, r.created_at desc limit 50""")
    cases = await p.fetch("""select k.id::text, k.order_id, k.reason, k.created_at, c.name customer from shop.cases k join shop.customers c on c.id=k.customer_id
                             where k.status='open' order by k.created_at desc limit 20""")
    return {"reviews": [{**dict(x), "amount": rs(x["amount_paise"]), "created_at": x["created_at"].isoformat()} for x in r],
            "cases": [{**dict(x), "created_at": x["created_at"].isoformat()} for x in cases]}


@router.post("/reviews/{refund_id}")
async def decide(refund_id: str, request: Request, u: User = Me):
    d = await _json(request)
    if not isinstance(d.get("approve"), bool):
        raise ApiError(400, "invalid_request", "'approve' must be true or false.", param="approve")
    if not await ledger.review(_uuid(refund_id), d["approve"], u.role):
        raise ApiError(409, "already_decided", "Someone has already decided this refund.")
    await _log(u, "approve refund" if d["approve"] else "reject refund", refund_id)
    return {"ok": True}


@router.get("/audit")
async def audit(u: User = Me):
    r = await (await db.pool()).fetch("select ts, actor, action, target, detail from audit_log order by id desc limit 100")
    return {"entries": [{**dict(x), "ts": x["ts"].isoformat(), "detail": json.loads(json.dumps(x["detail"], default=str))} for x in r]}
