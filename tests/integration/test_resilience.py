import asyncio
import time
import uuid

import pytest

from tests.conftest import GW, GW2, ask, mock, new_team, received
from tomato.gateway import breaker


async def test_unknown_model_routes_by_policy(http, key):
    r = await ask(http, key, model="auto")
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "openai/gpt-oss-20b"     # cheapest


@pytest.mark.parametrize("route", ["default", "fast", "quality"])
async def test_first_two_candidates_use_different_providers(http, key, route):
    await mock({"groq": "down", "gemini": "down"})
    r = await ask(http, key, model=route)
    providers = [x["provider"] for x in await received()]
    first, second = list(dict.fromkeys(providers))[:2]
    assert r.status_code == 503 and r.json()["error"]["code"] == "all_providers_failed"
    assert int(r.headers["retry-after"]) > 0 and first != second and len(providers) <= 4


async def test_a_known_model_is_used_first(http, key):
    r = await ask(http, key, model="gemini-3.1-flash-lite")
    assert r.headers["x-tomato-model"] == "gemini-3.1-flash-lite"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", ["groq", "gemini"])
async def test_chaos_still_succeeds_and_never_calls_that_provider(http, key, name, stream):
    model = {"groq": "openai/gpt-oss-20b", "gemini": "gemini-3.5-flash-lite"}[name]
    r = await ask(http, key, model=model, stream=stream, headers={"X-Tomato-Chaos": f"fail-provider={name}"})
    assert r.status_code == 200 and r.headers["x-tomato-provider"] != name
    assert await received(name) == []


async def test_failing_each_provider_in_turn_always_succeeds(http, key):
    for name in ["groq"] * 7 + ["gemini"] * 7 + ["groq"] * 2:
        r = await ask(http, key, headers={"X-Tomato-Chaos": f"fail-provider={name}"})
        assert r.status_code == 200 and r.headers["x-tomato-provider"] != name


async def test_chaos_failures_do_not_open_the_shared_breaker(http, key):
    for _ in range(8):
        await ask(http, key, headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert (await breaker.state("global", "groq"))["state"] == "closed"
    assert (await ask(http, await new_team())).headers["x-tomato-provider"] == "groq"


async def test_5xx_is_retried_once_then_falls_back(http, key):
    await mock({"groq": "down"})
    r = await ask(http, key)
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "gemini"
    assert len(await received("groq")) == 2 and r.headers["x-tomato-attempts"] == "3"


async def test_429_moves_on_at_once_without_a_breaker_failure(http, key):
    await mock({"groq": "rate"})
    r = await ask(http, key)
    assert r.status_code == 200 and len(await received("groq")) == 1
    assert (await breaker.state("global", "groq"))["failures"] == 0
    await ask(http, key)                                               # the cooled model is now skipped
    assert "openai/gpt-oss-20b" not in [x["body"]["model"] for x in (await received("groq"))[1:]]


async def test_400_tries_one_other_provider_then_returns_the_error(http, key):
    await mock({"groq": "bad"})
    assert (await ask(http, key)).status_code == 200
    await mock({"groq": "bad", "gemini": "bad"})
    r = await ask(http, key)
    assert r.status_code == 400 and len(await received()) == 2


async def test_breaker_opens_at_five_failures_and_skips_the_provider_in_both_processes(http, key):
    await mock({"groq": "down"})
    for _ in range(3):
        await ask(http, key)
    assert (await breaker.state("global", "groq"))["state"] == "open"
    before = len(await received("groq"))
    for url in (GW, GW2):
        assert (await ask(http, key, url=url)).status_code == 200
    assert len(await received("groq")) == before


# The state machine itself, with a clock we control -------------------------------------------

async def opened(scope, t):
    for _ in range(5):
        await breaker.record(scope, "p", False, now=t)


@pytest.fixture
def scope(stack):
    return "test:" + uuid.uuid4().hex


async def test_stays_closed_below_five_failures_or_half_error_rate(scope):
    for _ in range(4):
        await breaker.record(scope, "p", False, now=1000)
    assert await breaker.allow(scope, "p", now=1000) == "yes"
    for _ in range(9):
        await breaker.record(scope, "p", True, now=1000)
    await breaker.record(scope, "p", False, now=1001)                    # 5 of 14 is under half
    assert await breaker.allow(scope, "p", now=1001) == "yes"


async def test_old_failures_are_forgotten_after_the_window(scope):
    for _ in range(4):
        await breaker.record(scope, "p", False, now=1000)
    await breaker.record(scope, "p", False, now=1040)
    assert await breaker.allow(scope, "p", now=1040) == "yes"


async def test_half_open_lets_exactly_one_probe_through(scope):
    await opened(scope, 1000)
    assert await breaker.allow(scope, "p", now=1014) == "no"
    got = await asyncio.gather(*[breaker.allow(scope, "p", now=1015) for _ in range(20)])
    assert got.count("probe") == 1 and got.count("no") == 19


async def test_two_good_probes_close_it(scope):
    await opened(scope, 1000)
    for t in (1015, 1016):
        assert await breaker.allow(scope, "p", now=t) == "probe"
        await breaker.record(scope, "p", True, now=t)
    assert (await breaker.state(scope, "p", now=1016))["state"] == "closed"


async def test_failed_probe_doubles_the_wait_up_to_120(scope):
    t = 1000
    await opened(scope, t)
    for wait in (15, 30, 60, 120, 120):
        assert await breaker.allow(scope, "p", now=t + wait - 1) == "no"
        t += wait
        assert await breaker.allow(scope, "p", now=t) == "probe"
        await breaker.record(scope, "p", False, now=t)


async def test_a_lost_probe_does_not_block_forever(scope):
    await opened(scope, 1000)
    assert await breaker.allow(scope, "p", now=1015) == "probe"          # that process dies here
    assert await breaker.allow(scope, "p", now=1016) == "no"
    assert await breaker.allow(scope, "p", now=1090) == "probe"


async def test_when_everything_is_open_one_request_may_test_a_provider(http, key):
    for p in ("groq", "gemini"):
        for _ in range(5):
            await breaker.record("global", p, False)
    r = await ask(http, key)
    assert r.status_code == 200


async def test_waits_a_moment_for_quota_instead_of_failing(http, key):
    await mock({"groq": "busy", "gemini": "busy"})                    # both say "try again in 1 second"
    waiting = asyncio.create_task(ask(http, key))
    await asyncio.sleep(0.8)
    await mock()
    r = await waiting
    assert r.status_code == 200 and r.elapsed.total_seconds() < 5
    assert float(r.headers["x-tomato-overhead-ms"]) < 500              # waiting is the provider's time, not ours


async def test_does_not_wait_when_the_quota_is_far_away(http, key):
    await mock({"groq": "quota", "gemini": "quota"})                  # both say "try again in 10 minutes"
    r = await ask(http, key)
    assert r.status_code == 503 and r.elapsed.total_seconds() < 3 and int(r.headers["retry-after"]) >= 60


@pytest.mark.parametrize("chaos", [False, True])
async def test_a_failing_provider_does_not_use_up_the_tries_of_a_healthy_one(http, key, chaos):
    """Groq is down and Gemini's cheapest model is out of quota. Gemini's other model can still answer."""
    await mock({**({} if chaos else {"groq": "down"}), "gemini/gemini-3.1-flash-lite": "quota"})
    r = await ask(http, key, headers={"X-Tomato-Chaos": "fail-provider=groq"} if chaos else None)
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "gemini-3.5-flash-lite"


async def test_waiting_for_quota_never_floods_the_providers(http, key):
    await mock({"groq": "busy", "gemini": "busy"})                    # "try again in 1 second", every time
    r = await ask(http, key)
    assert r.status_code == 503 and len(await received()) <= 12


async def test_a_429_does_not_count_as_one_of_our_daily_calls(http, key):
    from tests.conftest import redis_client
    await mock({"groq": "rate"})
    await ask(http, key)
    keys = [k async for k in redis_client().scan_iter("cap:groq:*:all")]
    assert [int(await redis_client().get(k)) for k in keys] == [0]


async def test_a_resting_model_is_not_called_again(http, key):
    await mock({"groq": "quota", "gemini": "quota"})                  # "try again in 10 minutes"
    await ask(http, key)
    before = len(await received())
    r = await ask(http, key)
    assert r.status_code == 503 and int(r.headers["retry-after"]) > 60 and len(await received()) == before
    assert r.headers["x-tomato-attempts"] == "0"                       # skipped models are not calls


async def test_a_429_during_a_breaker_test_frees_the_test_slot(http, key):
    now = time.time()
    for _ in range(5):
        await breaker.record("global", "groq", False, now=now - 20)
    await mock({"groq": "rate"})
    assert (await ask(http, key, model="openai/gpt-oss-20b")).status_code == 200
    assert "openai/gpt-oss-20b" in [x["body"]["model"] for x in await received("groq")]
    assert await breaker.allow("global", "groq") == "probe"


async def test_a_bug_in_the_middle_of_a_call_gives_the_money_back(key, monkeypatch):
    from tomato.common.config_store import team_by_key
    from tomato.gateway import attempt, budget
    from tomato.gateway.context import Ctx
    team = await team_by_key(key)
    body = {"messages": [{"role": "user", "content": "x"}]}

    async def broken(*_):
        raise RuntimeError("bug")
    monkeypatch.setattr(attempt, "_call", broken)
    with pytest.raises(RuntimeError):
        await attempt.run(Ctx("tr_bug", team, body, requested_model="auto"), body, stream=False)
    assert (await budget.usage(team))["reserved"] == 0


async def test_daily_calls_are_shared_so_nobody_can_take_them_all(stack, monkeypatch):
    from tomato.common import settings
    from tomato.gateway import budget
    monkeypatch.setitem(settings.PROVIDER_DAILY_CALLS, "groq", 100)
    for _ in range(30):
        await budget.count_call("groq", "api", "team-a")
    assert await budget.no_quota("groq", "api", "team-a") == "team_share"      # one team: at most 30%
    assert await budget.no_quota("groq", "api", "team-b") == ""
    for i in range(45):
        await budget.count_call("groq", "api", f"team-{i}")
    assert await budget.no_quota("groq", "api", "team-new") == "daily_cap"     # all outside keys: at most 75%
    assert await budget.no_quota("groq", "shared", "agent") == ""              # the demo pages still work


async def test_evals_have_their_own_smaller_share(stack, monkeypatch):
    from tomato.common import settings
    from tomato.gateway import budget
    monkeypatch.setitem(settings.PROVIDER_DAILY_CALLS, "groq", 100)
    for _ in range(20):
        await budget.count_call("groq", "evals", "team-j")
    assert await budget.no_quota("groq", "evals", "team-k") == "daily_cap"
    assert await budget.no_quota("groq", "api", "team-j") == "" == await budget.no_quota("groq", "shared", "agent")


async def test_using_up_the_daily_share_is_explained(http, key):
    from tests.conftest import redis_client
    from tomato.common.config_store import team_by_key
    from tomato.gateway.budget import period_key
    team, day = await team_by_key(key), period_key("day", time.time())
    for p in ("groq", "gemini"):
        await redis_client().set(f"cap:{p}:{day}:{team.team_id}", 10**7)
    r = await ask(http, key)
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit_reached" and int(r.headers["retry-after"]) > 0
