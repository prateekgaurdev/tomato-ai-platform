"""The model list, refreshed from Redis/Postgres every 2 seconds per process."""
import json
import time

from ..common import db
from ..common.money import milli_price
from ..common.redis import client
from ..common.types import ModelRow

_cache: tuple[float, list[ModelRow]] = (0.0, [])


async def models() -> list[ModelRow]:
    global _cache
    if time.monotonic() - _cache[0] < 2 and _cache[1]:
        return _cache[1]
    raw = await client().get("cfg:models")
    if raw is None:
        rows = await (await db.pool()).fetch("select name, provider, in_usd, out_usd, quality, seed_ms, reasoning from models where enabled")
        raw = json.dumps([{"name": r["name"], "provider": r["provider"], "in_milli": milli_price(r["in_usd"]),
                           "out_milli": milli_price(r["out_usd"]), "quality": r["quality"], "seed_ms": r["seed_ms"],
                           "reasoning": r["reasoning"]} for r in rows])
        await client().set("cfg:models", raw, ex=300)
    _cache = (time.monotonic(), [ModelRow(**m) for m in json.loads(raw)])
    return _cache[1]


async def model(name: str) -> ModelRow | None:
    return next((m for m in await models() if m.name == name), None)


async def publish() -> None:
    global _cache
    _cache = (0.0, [])
    await client().delete("cfg:models")
