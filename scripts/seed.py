"""Create the tables and the starting data. Safe to run on every deploy."""
import asyncio
import random

import asyncpg

from tomato.common import db, settings
from tomato.common.config_store import create_team, hash_key, publish_team, team_by_key
from tomato.common.redis import client
from tomato.common.sample import add_sample

GROQ_URL = "https://console.groq.com/docs/models"
GEMINI_URL = "https://aistudio.google.com/docs/pricing"
# name, provider, USD per 1M in, USD per 1M out, quality 0-100, first-token guess in ms, reasoning, source
MODELS = [
    ("openai/gpt-oss-20b", "groq", 0.17, 0.36, 70, 350, True, GROQ_URL),
    ("openai/gpt-oss-120b", "groq", 0.33, 0.71, 84, 420, True, GROQ_URL),
    ("gemini-3.1-flash-lite", "gemini", 0.25, 1.50, 78, 900, False, GEMINI_URL),
    ("gemini-3.5-flash-lite", "gemini", 0.30, 2.50, 86, 950, False, GEMINI_URL),
    *[(n, "mock", 0.17, 0.36, 1, 150, False, "simulated") for n in
      ("mock-fast", "mock-slow", "mock-down", "mock-cut", "mock-nousage", "mock-badjson")],
]


DEMO_TEAMS = [("Customer support", "cheapest", 50), ("Restaurant search", "fastest", 50), ("Menu writing", "best_quality", 50), ("Platform analyst", "best_quality", 100)]
READABLE = "teams, traces, usage_ledger, models, feedback, shadow_results, experiments, routes"


async def readonly_role(p) -> None:
    """The dashboard and the MCP server read through this role. It cannot write, and it cannot see API keys."""
    if not settings.READONLY_DB_PASSWORD:
        return
    async with p.acquire() as c, c.transaction():
        await c.execute("select pg_advisory_xact_lock(4243)")
        verb = "alter" if await c.fetchval("select 1 from pg_roles where rolname='tomato_ro'") else "create"
        await c.execute(await c.fetchval("select format($1 || ' role tomato_ro login password %L', $2::text)", verb, settings.READONLY_DB_PASSWORD))
        await c.execute("alter role tomato_ro set default_transaction_read_only = on; alter role tomato_ro set statement_timeout = '8s'")
        await c.execute(f"grant usage on schema public to tomato_ro; grant select on {READABLE} to tomato_ro")


async def demo_teams(p) -> None:
    for name, policy, rupees in DEMO_TEAMS:
        if await p.fetchval("select 1 from teams where name=$1 and kind='demo'", name):
            continue
        team = await team_by_key(await create_team(name, kind="demo", rpm=120, budget_micro=rupees * 1_000_000, pool="shared", default_policy=policy))
        if name == "Customer support":
            await add_sample(team.team_id)
            await p.execute("""insert into experiments (team_id, route, name, split, arm_a, arm_b) values ($1::uuid, 'default', 'Groq or Gemini for complaints', 50, $2, $3)""",
                            team.team_id, {"model": "openai/gpt-oss-20b", "prompt_version": None}, {"model": "gemini-3.1-flash-lite", "prompt_version": None})
            await publish_team(team.team_id)


async def main() -> None:
    applied = await db.migrate()
    p = await db.pool()
    await p.executemany(
        """insert into models (name, provider, in_usd, out_usd, quality, seed_ms, reasoning, price_source, price_date)
           values ($1,$2,$3,$4,$5,$6,$7,$8,'2026-12-26')
           on conflict (name) do update set in_usd=$3, out_usd=$4, reasoning=$7, price_source=$8, price_date='2026-12-26'""", MODELS)
    await client().delete("cfg:models")
    if settings.AGENT_GATEWAY_KEY and not await p.fetchval("select 1 from api_keys where key_hash=$1", hash_key(settings.AGENT_GATEWAY_KEY)):
        await create_team("Refund agent", kind="demo", rpm=600, budget_micro=300_000_000, pool="shared", cache_enabled=False,
                          default_policy="best_quality", raw_key=settings.AGENT_GATEWAY_KEY)
    await demo_teams(p)
    for n in range(6):
        try:
            await readonly_role(p)
            break
        except asyncpg.PostgresError:                  # roles are shared by the whole server: someone else may be changing it
            if n == 5:
                raise
            await asyncio.sleep(0.3 + random.random())
    print("migrations applied:", applied or "none", "| models:", len(MODELS))
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
