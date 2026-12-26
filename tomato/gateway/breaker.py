"""Circuit breaker: stop calling a provider that is failing, then test it carefully.

closed    -> open       5+ failures and at least half of calls failing in the last 30 seconds
open      -> half_open  after 15 seconds, for exactly one test request at a time
half_open -> closed     two test requests in a row succeed
half_open -> open       a test fails; the wait doubles, up to 120 seconds
"""
import json
import time

from ..common.redis import client, run_script


def _key(scope: str, provider: str) -> str:
    return f"brk:{scope}:{provider}"


async def _event(scope: str, provider: str, what: str, now: float) -> None:
    if scope == "global":
        r = client()
        await r.lpush("brklog", json.dumps({"ts": now, "provider": provider, "event": what}))
        await r.ltrim("brklog", 0, 49)


async def allow(scope: str, provider: str, now: float | None = None, force: bool = False) -> str:
    """'yes', 'no', or 'probe' (you hold the only test slot). `force` may test before the wait is over."""
    now = time.time() if now is None else now
    return (await run_script("breaker", [_key(scope, provider)], ["force" if force else "allow", now]))[0]


async def record(scope: str, provider: str, ok: bool | None, now: float | None = None) -> None:
    """ok=None: the call said nothing about health (a 429, a bad request), so only give the test slot back."""
    now = time.time() if now is None else now
    what, _ = await run_script("breaker", [_key(scope, provider)], [{True: "ok", False: "fail", None: "free"}[ok], now])
    if what:
        await _event(scope, provider, what, now)


async def state(scope: str, provider: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    h = await client().hgetall(_key(scope, provider))
    b = int(now // 5)
    count = lambda c: sum(int(h.get(f"{c}{b - i}", 0)) for i in range(6))  # noqa: E731
    st = h.get("state", "closed")
    wait = max(0, round(float(h.get("opened", 0)) + float(h.get("wait", 15)) - now)) if st == "open" else 0
    return {"state": st, "failures": count("f"), "successes": count("s"), "retry_in_s": wait}
