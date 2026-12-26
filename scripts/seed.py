"""Create the tables and the starting data. Safe to run on every deploy."""
import asyncio

from tomato.common import db, settings
from tomato.common.config_store import create_team, hash_key
from tomato.common.redis import client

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
    print("migrations applied:", applied or "none", "| models:", len(MODELS))
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
