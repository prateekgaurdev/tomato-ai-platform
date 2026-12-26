"""Small per-visitor limits for the public pages."""
import os

from fastapi import Request

from ..common.errors import ApiError
from ..common.redis import client


def ip_of(request: Request) -> str:
    # Caddy is the only way in and sets this header itself, so a visitor cannot fake it.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


async def per_ip(request: Request, what: str, limit: int, seconds: int) -> None:
    if os.environ.get("PUBLIC_LIMITS") == "off":
        return
    k = f"ip:{what}:{ip_of(request)}"
    n = await client().incr(k)
    if n == 1:
        await client().expire(k, seconds)
    if n > limit:
        raise ApiError(429, "rate_limit_exceeded", "Too many tries from this address. Please wait a little.",
                       retry_after=max(1, await client().ttl(k)))
