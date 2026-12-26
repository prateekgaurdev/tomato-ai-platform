import asyncio
import time

import pytest

from tests.conftest import ENV, P, ask, eventually, mock, new_team, received
from tomato.common import db
from tomato.common.config_store import team_by_key
from tomato.common.errors import ApiError
from tomato.common.money import cost_micro, milli_price
from tomato.common.redis import client
from tomato.common.types import Usage
from tomato.gateway import budget, catalog


def test_cost_is_rounded_up_to_a_whole_micro_rupee():
    assert milli_price(0.17) == 15300                                    # $0.17/M at ₹90 = ₹15.3/M = 15.3 micro/token
    assert cost_micro(15300, 32400, 1, 0) == 16
    assert cost_micro(15300, 32400, 1000, 500) == 31500


async def test_parallel_calls_cannot_overspend(http):
    model = await catalog.model("mock-fast")
    one = cost_micro(model.in_milli, model.out_milli, 200, 1024)
    key = await new_team(budget_micro=one * 10)
    codes = [r.status_code for r in await asyncio.gather(*[ask(http, key, text=f"q{i}", model="mock-fast") for i in range(30)])]
    spent = (await budget.usage(await team_by_key(key)))["spent"]
    assert set(codes) <= {200, 429} and 1 <= codes.count(200) and codes.count(429) >= 1
    assert 0 < spent <= one * 10


async def test_exhausted_budget_is_a_clear_429(http):
    key = await new_team(budget_micro=0)
    r = await ask(http, key)
    e = r.json()["error"]
    assert r.status_code == 429 and e["code"] == "budget_exceeded" and "₹" in e["message"] and "resets" in e["message"]
    assert await received() == []


async def test_token_budget_is_enforced_separately(http):
    key = await new_team(budget_micro=None, budget_tokens=600)
    codes = [(await ask(http, key, text=f"question {i}")).status_code for i in range(12)]
    assert codes[0] == 200 and 429 in codes
    r = await ask(http, key)
    assert "token" in r.json()["error"]["message"]


async def test_rpm_limit_has_retry_after_and_counts_per_key(http):
    key = await new_team(rpm=3)
    codes = [(await ask(http, key, text=str(i))).status_code for i in range(4)]
    assert codes == [200, 200, 200, 429]
    r = await ask(http, key)
    assert r.json()["error"]["code"] == "rate_limit_exceeded" and 1 <= int(r.headers["retry-after"]) <= 60
    assert (await ask(http, await new_team(rpm=3))).status_code == 200


async def test_charge_equals_the_provider_usage(http, key):
    r = await ask(http, key, text="count me")
    u, m = r.json()["usage"], await catalog.model(r.headers["x-tomato-model"])
    spent = await budget.usage(await team_by_key(key))
    assert spent["spent"] == cost_micro(m.in_milli, m.out_milli, u["prompt_tokens"], u["completion_tokens"])
    assert spent["tokens"] == u["total_tokens"] and spent["reserved"] == 0


async def test_small_remainder_lowers_the_output_limit_and_then_refuses(stack):
    m = await catalog.model("mock-fast")
    team = await team_by_key(await new_team(budget_micro=cost_micro(m.in_milli, m.out_milli, 100, 400)))
    r = await budget.reserve(team, m, 100, 1024)
    assert 395 <= r.max_output <= 400
    await budget.release(r)
    team = await team_by_key(await new_team(budget_micro=cost_micro(m.in_milli, m.out_milli, 100, 200)))
    with pytest.raises(ApiError) as e:
        await budget.reserve(team, m, 100, 1024)
    assert e.value.code == "budget_exceeded"
    assert (await budget.reserve(team, m, 100, 50)).max_output == 50     # the caller asked for little: that fits


async def test_missing_usage_is_charged_at_the_reservation(http, key):
    r = await ask(http, key, model="mock-nousage", max_tokens=300)
    assert r.status_code == 200
    m = await catalog.model("mock-nousage")
    assert (await budget.usage(await team_by_key(key)))["spent"] >= cost_micro(m.in_milli, m.out_milli, 0, 300)


async def test_max_completion_tokens_also_bounds_the_estimate(http, key):
    await ask(http, key, max_completion_tokens=700)
    body = (await received("groq"))[-1]["body"]
    assert 700 <= (body.get("max_completion_tokens") or body.get("max_tokens")) <= 1200


async def test_failed_attempts_cost_nothing(http, key):
    await mock({"groq": "down"})
    r = await ask(http, key)
    u, m = r.json()["usage"], await catalog.model(r.headers["x-tomato-model"])
    s = await budget.usage(await team_by_key(key))
    assert s["reserved"] == 0 and s["spent"] == cost_micro(m.in_milli, m.out_milli, u["prompt_tokens"], u["completion_tokens"])


async def test_settles_in_the_period_that_reserved_it(stack):
    team = await team_by_key(await new_team(period="day"))
    m = await catalog.model("mock-fast")
    before_midnight = 1798223390.0                                       # 26 Dec 2026, 23:59:50 IST... or near it
    r = await budget.reserve(team, m, 10, 300, now=before_midnight)
    await budget.settle(r, Usage(10, 20), "answer", "tr_x", now=before_midnight + 86400)
    assert (await budget.usage(team, now=before_midnight))["tokens"] == 30
    assert (await budget.usage(team, now=before_midnight + 86400))["tokens"] == 0


async def test_a_stale_reservation_is_charged_once(stack):
    team = await team_by_key(await new_team())
    m, now = await catalog.model("mock-fast"), time.time()
    r = await budget.reserve(team, m, 10, 300, now=now - 200)
    assert await budget.sweep_stale(now=now) >= 1
    spent = (await budget.usage(team))["spent"]
    assert spent == r.micro and (await budget.usage(team))["reserved"] == 0
    await budget.settle(r, Usage(10, 20), "answer", "tr_x")               # the late answer changes nothing
    assert (await budget.usage(team))["spent"] == spent


async def test_ledger_equals_counter_and_counter_survives_a_redis_wipe(http, key):
    for i in range(5):
        await ask(http, key, text=f"n{i}")
    team = await team_by_key(key)
    want = (await budget.usage(team))["spent"]
    p = await db.pool()

    async def ledger():
        return (await p.fetchval("select sum(cost_micro) from usage_ledger where team_id=$1", team.team_id)) == want
    assert await eventually(ledger)
    await client().delete(budget.key(team))
    assert (await budget.usage(team))["spent"] == want


async def test_redis_down_gives_503_not_unlimited_spending(stack):
    """A gateway pointed at a dead Redis must refuse, in the normal error format."""
    import os
    import subprocess
    import sys

    import httpx
    env = {**os.environ, **ENV, "REDIS_URL": "redis://127.0.0.1:1/0"}
    pr = subprocess.Popen([sys.executable, "-m", "uvicorn", "tomato.gateway.app:app", "--port", str(P["spare"])], env=env,  # noqa: ASYNC220
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            async def up():
                try:
                    return (await c.get(f"http://127.0.0.1:{P['spare']}/livez")).status_code == 200
                except httpx.HTTPError:
                    return False
            assert await eventually(up, 25)
            r = await ask(c, "tmk_x", url=f"http://127.0.0.1:{P['spare']}")
            assert r.status_code == 503 and r.json()["error"]["code"] == "platform_unavailable"
    finally:
        pr.terminate()
