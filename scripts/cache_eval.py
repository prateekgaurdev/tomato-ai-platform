"""How often would the cache give a wrong answer? Runs labelled question pairs through all three gates.

    docker compose exec -T gateway-a python -m scripts.cache_eval < tests/fixtures/near_miss.jsonl
Uses about 25 small calls to the cheapest real model.
"""
import asyncio
import json
import sys
import time
import uuid

from tomato.common import db
from tomato.common.config_store import create_team, team_by_key
from tomato.gateway.cache import SYSTEM
from tomato.gateway.context import Ctx
from tomato.gateway.embed import embed
from tomato.gateway.factcheck import conflict, facts
from tomato.gateway.internal import ask_json


async def gate(team, p: dict) -> tuple[str, float]:
    """Which gate stopped this pair, or 'hit'."""
    a, b = await embed(p["a"]), await embed(p["b"])
    score = sum(x * y for x, y in zip(a, b)) / (sum(x * x for x in a) * sum(y * y for y in b)) ** 0.5
    if score < team.cache_threshold:
        return "similarity", score
    if why := conflict(facts(p["a"]), facts(p["b"])):
        return "facts: " + why, score
    pair = json.dumps({"first": p["a"], "second": p["b"]}, ensure_ascii=False)
    for _ in range(4):
        if d := await ask_json(Ctx("tr_" + uuid.uuid4().hex[:24], team, {}), "cache_check", SYSTEM, pair, 20):
            return ("hit" if d.get("same") is True else "model"), score
        await asyncio.sleep(8)                                    # free limits are per minute
    return "no answer", score


async def main() -> None:
    pairs = [json.loads(x) for x in sys.stdin.read().splitlines() if x.strip()]
    team = await team_by_key(await create_team("cache-eval-" + uuid.uuid4().hex[:6], kind="lab", rpm=1000, budget_micro=10**8, cache_enabled=True, expires_days=1))
    t, slots = time.time(), asyncio.Semaphore(3)

    async def one(p):
        async with slots:
            return p, *await gate(team, p)
    done = await asyncio.gather(*[one(p) for p in pairs])
    for p, g, score in done:
        if (g == "hit") != p["same"]:
            print(f"{'WRONG HIT' if g == 'hit' else 'missed  '}  {score:.2f} {g:<14} {p['a']} | {p['b']}")
    diff, same = [g for p, g, _ in done if not p["same"]], [g for p, g, _ in done if p["same"]]
    print(f"threshold {team.cache_threshold:.2f}, {time.time() - t:.0f} s")
    print(f"different questions: {diff.count('hit')} wrong hits in {len(diff)}. Stopped by similarity {diff.count('similarity')}, "
          f"facts {sum(g.startswith('facts') for g in diff)}, model {diff.count('model')}, no answer {diff.count('no answer')}")
    print(f"same question reworded: {same.count('hit')} hits in {len(same)}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
