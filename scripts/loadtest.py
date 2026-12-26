"""How much time does the gateway itself add? Streams answers from the simulated provider and measures.

Run it on the server, inside the network:
    docker compose run --rm -T control python -m scripts.loadtest
"""
import argparse
import asyncio
import os
import platform
import statistics
import time
import uuid

import httpx

from tomato.common import db, settings
from tomato.common.config_store import create_team


def pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))] if s else 0.0


async def run(name: str, users: int, seconds: float, cache: bool, urls: list[str], pace: float) -> None:
    key = await create_team("loadtest-" + uuid.uuid4().hex[:6], kind="lab", rpm=1_000_000, budget_micro=10**12, cache_enabled=cache,
                            allow_mock=True, expires_days=1)          # mock-fast only: no real provider is called
    overhead: list[float] = []
    bad = 0
    end = time.perf_counter() + seconds

    async def user(n: int, http: httpx.AsyncClient) -> None:
        nonlocal bad
        i = 0
        await asyncio.sleep(pace * n / users)                  # do not all start in the same instant
        while time.perf_counter() < end:
            i += 1
            t = time.perf_counter()
            text = f"What should I eat for dinner, option {n}-{i}?"
            try:
                async with http.stream("POST", urls[n % len(urls)] + "/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                       json={"model": "mock-fast", "stream": True, "messages": [{"role": "user", "content": text}]}) as r:
                    if r.status_code != 200:
                        bad += 1
                        await r.aread()
                        continue
                    overhead.append(float(r.headers["x-tomato-overhead-ms"]))
                    last = ""
                    async for line in r.aiter_lines():
                        last = line or last
                    bad += last != "data: [DONE]"                        # a cut stream is a failure too
            except httpx.HTTPError:
                bad += 1
            await asyncio.sleep(max(0.0, pace - (time.perf_counter() - t)))

    async with httpx.AsyncClient(timeout=60, limits=httpx.Limits(max_connections=users + 10)) as http:
        await asyncio.gather(*[user(n, http) for n in range(users)])
    print(f"{name:<34} {len(overhead):>6} streams  {len(overhead) / seconds:>6.1f}/s  failed {bad:<3} overhead p50 {pct(overhead, .5):>6.1f} ms  "
          f"p95 {pct(overhead, .95):>6.1f} ms  mean {statistics.fmean(overhead) if overhead else 0:.1f} ms")


async def main() -> None:
    a = argparse.ArgumentParser()
    a.add_argument("--users", type=int, default=50)
    a.add_argument("--seconds", type=float, default=20)
    a.add_argument("--pace", type=float, default=2.0, help="seconds from one question to the next, as with a real model")
    a.add_argument("--url", action="append")
    args = a.parse_args()
    urls = args.url or [settings.GATEWAY_URL]
    print(f"{os.cpu_count()} CPUs, {platform.machine()}, {args.users} streams at once, {len(urls)} gateway(s)")
    await run("cache off", args.users, args.seconds, False, urls, args.pace)
    await run("cache on, every question new", args.users, args.seconds, True, urls, args.pace)
    await run("as fast as possible, cache off", args.users, args.seconds, False, urls, 0)
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
