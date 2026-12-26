"""One Redis client per process, plus a loader for the Lua scripts."""
import pathlib

import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError
from redis.exceptions import TimeoutError as RedisTimeoutError

from . import settings

REDIS_DOWN = (RedisConnectionError, RedisTimeoutError, OutOfMemoryError, OSError)
LUA = pathlib.Path(__file__).resolve().parents[1] / "gateway" / "lua"
_client: aioredis.Redis | None = None
_scripts: dict[str, object] = {}


def client() -> aioredis.Redis:
    global _client
    if _client is None:
        _client = aioredis.from_url(settings.REDIS_URL, decode_responses=True,
                                    socket_timeout=2, socket_connect_timeout=1, max_connections=200)
    return _client


async def run_script(name: str, keys: list[str], args: list) -> list:
    """Run lua/<name>.lua. Redis runs a script as one step, so no other request can interleave."""
    if name not in _scripts:
        _scripts[name] = client().register_script((LUA / f"{name}.lua").read_text(encoding="utf8"))
    return await _scripts[name](keys=keys, args=args)
