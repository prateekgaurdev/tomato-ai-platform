"""Teams and keys. Postgres is the truth; Redis holds the copy the hot path reads.

When an admin changes something we delete the Redis copy, so every gateway process sees the change on
its next request. That is how a prompt or a budget changes without a deploy.
"""
import hashlib
import json
import secrets
from dataclasses import asdict

from . import db
from .redis import client
from .types import TeamConfig

TTL = 300
DEFAULT_ROUTES = (("default", "cheapest"), ("fast", "fastest"), ("quality", "best_quality"))


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


_SELECT = """
select t.id::text team_id, t.name, t.kind, t.rpm, t.budget_micro, t.budget_tokens, t.period, t.cache_enabled,
       t.cache_threshold, t.cache_ttl_s, t.blocked_topics, t.default_route, t.allow_mock, t.pool,
       extract(epoch from t.expires_at)::float8 expires_at,
       coalesce((select jsonb_object_agg(r.name, jsonb_build_object('policy', r.policy, 'models', r.models,
                 'shadow_model', r.shadow_model, 'shadow_pct', r.shadow_pct)) from routes r where r.team_id = t.id), '{}') routes,
       coalesce((select jsonb_agg(jsonb_build_object('id', e.id, 'route', e.route, 'split', e.split,
                 'arm_a', e.arm_a, 'arm_b', e.arm_b)) from experiments e where e.team_id = t.id and e.active), '[]') experiments
from teams t"""


async def _cached(cache_key: str, sql: str, arg: str, key_id_from_row: bool) -> TeamConfig | None:
    r = client()
    if (hit := await r.get(cache_key)) is not None:
        return TeamConfig(**json.loads(hit)) if hit != "null" else None
    row = await (await db.pool()).fetchrow(sql, arg)
    if row is None:
        await r.set(cache_key, "null", ex=10)              # stops a wrong key from hitting Postgres every time
        return None
    d = dict(row)
    d["key_id"] = d.get("key_id") if key_id_from_row else "internal"
    cfg = TeamConfig(**d)
    await r.set(cache_key, json.dumps(asdict(cfg)), ex=TTL)
    return cfg


async def team_by_key(raw: str) -> TeamConfig | None:
    h = hash_key(raw)
    sql = _SELECT.replace("select t.id::text team_id", "select k.id::text key_id, t.id::text team_id") + \
        " join api_keys k on k.team_id = t.id where k.key_hash = $1 and k.revoked_at is null"
    return await _cached(f"cfg:key:{h}", sql, h, True)


async def team_by_id(team_id: str) -> TeamConfig | None:
    return await _cached(f"cfg:team:{team_id}", _SELECT + " where t.id::text = $1", team_id, False)


async def publish_team(team_id: str) -> None:
    """Forget the cached copies so the next request reads the new settings."""
    hashes = await (await db.pool()).fetch("select key_hash from api_keys where team_id::text = $1", str(team_id))
    await client().delete(f"cfg:team:{team_id}", *[f"cfg:key:{h['key_hash']}" for h in hashes])


async def add_key(team_id: str, label: str = "default", raw: str | None = None) -> str:
    raw = raw or "tmk_" + secrets.token_urlsafe(32)
    await (await db.pool()).execute(
        "insert into api_keys (team_id, label, key_hash, prefix) values ($1::uuid, $2, $3, $4) on conflict (key_hash) do nothing",
        team_id, label, hash_key(raw), raw[:10])
    await client().delete(f"cfg:key:{hash_key(raw)}")
    return raw


async def create_team(name: str, *, kind: str = "team", rpm: int = 60, budget_micro: int | None = 20_000_000,
                      budget_tokens: int | None = None, period: str = "month", blocked_topics: list[str] | None = None,
                      cache_enabled: bool = True, cache_threshold: float | None = None, allow_mock: bool = False,
                      pool: str = "api", owner: str | None = None, expires_days: int | None = None,
                      default_policy: str = "cheapest", raw_key: str | None = None) -> str:
    """Create a team with one key and three routes. Returns the raw key, which is never stored."""
    p = await db.pool()
    async with p.acquire() as c, c.transaction():
        tid = await c.fetchval(
            """insert into teams (name, kind, rpm, budget_micro, budget_tokens, period, blocked_topics, cache_enabled,
                                  cache_threshold, allow_mock, pool, owner, expires_at)
               values ($1,$2,$3,$4,$5,$6,$7,$8,coalesce($9,0.78),$10,$11,$12, now() + make_interval(days => $13)) returning id""",
            name, kind, rpm, budget_micro, budget_tokens, period, blocked_topics or [], cache_enabled,
            cache_threshold, allow_mock, pool, owner, expires_days)
        for route, policy in DEFAULT_ROUTES:
            await c.execute("insert into routes (team_id, name, policy) values ($1,$2,$3)", tid, route,
                            default_policy if route == "default" else policy)
    return await add_key(str(tid), raw=raw_key)
