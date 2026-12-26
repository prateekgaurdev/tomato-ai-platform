"""Postgres pool, JSON handling and migrations."""
import json
import pathlib

import asyncpg

from . import settings

_pools: dict[str, asyncpg.Pool] = {}
MIGRATIONS = pathlib.Path(__file__).resolve().parents[2] / "migrations"


async def _init(conn: asyncpg.Connection) -> None:
    for kind in ("json", "jsonb"):
        await conn.set_type_codec(kind, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def pool(url: str | None = None) -> asyncpg.Pool:
    url = url or settings.DATABASE_URL
    if url not in _pools:
        _pools[url] = await asyncpg.create_pool(url, min_size=1, max_size=8, init=_init, command_timeout=15)
    return _pools[url]


async def close() -> None:
    for p in _pools.values():
        await p.close()
    _pools.clear()


async def migrate() -> list[str]:
    """Apply each file in migrations/ once, in order. Safe to run from several services at once."""
    done: list[str] = []
    p = await pool()
    async with p.acquire() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(4242)")
        await conn.execute("create table if not exists schema_migrations (name text primary key)")
        have = {r["name"] for r in await conn.fetch("select name from schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name not in have:
                await conn.execute(f.read_text(encoding="utf8"))
                await conn.execute("insert into schema_migrations values ($1)", f.name)
                done.append(f.name)
    return done
