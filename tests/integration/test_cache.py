import asyncio
import json
import time

import pytest

from tests.conftest import GW, ask, bearer, eventually, mock, new_team, received
from tomato.common import db
from tomato.common.config_store import team_by_key
from tomato.gateway import budget
from tomato.gateway.context import Ctx
from tomato.gateway.internal import ask_json

Q, REWORDED = "What is your refund policy?", "Can you explain the refund policy?"
YES = {"match": "single answer", "reply": '{"same": true}', "times": 99}
NO = {"match": "single answer", "reply": '{"same": false}', "times": 99}


@pytest.fixture
async def ck(stack):
    return await new_team(cache_enabled=True)


def status(r):
    return r.headers["x-tomato-cache"]


async def test_exact_repeat_hits_and_costs_nothing(http, ck):
    first = await ask(http, ck, Q)
    spent = (await budget.usage(await team_by_key(ck)))["spent"]
    again = await ask(http, ck, Q)
    assert (status(first), status(again)) == ("miss", "hit")
    assert again.json()["choices"] == first.json()["choices"] and again.json()["id"] != first.json()["id"]
    assert (await budget.usage(await team_by_key(ck)))["spent"] == spent and len(await received()) == 1


async def test_a_rewording_hits_after_the_meaning_check(http, ck):
    await mock(rules=[YES])
    await ask(http, ck, Q)
    r = await ask(http, ck, REWORDED)
    assert status(r) == "hit" and len(await received()) == 2


async def test_the_meaning_check_can_refuse(http, ck):
    await mock(rules=[NO])
    await ask(http, ck, "Which restaurants are open in Mumbai?")
    r = await ask(http, ck, "Which restaurants are open in Delhi?")
    assert status(r) == "miss"
    p = await db.pool()

    async def reason():
        return await p.fetchval("select cache_reason from traces where trace_id=$1", r.headers["x-tomato-trace-id"])
    assert await eventually(reason) == "meaning"


@pytest.mark.parametrize("a,b", [("What is the fee for 3 km?", "What is the fee for 8 km?"),
                                 ("How do I enable notifications?", "How do I disable notifications?")])
async def test_a_changed_fact_misses_without_asking_a_model(http, ck, a, b):
    await mock(rules=[YES])
    await ask(http, ck, a)
    assert status(await ask(http, ck, b)) == "miss"
    assert not any("single answer" in json.dumps(x["body"]) for x in await received())


async def test_a_broken_meaning_check_is_a_miss(http, ck):
    await mock(rules=[{"match": "single answer", "reply": "perhaps", "times": 9}])
    await ask(http, ck, Q)
    assert status(await ask(http, ck, REWORDED)) == "miss"


async def test_teams_never_share_answers(http, ck):
    await mock(rules=[YES])
    await ask(http, ck, Q)
    other = await new_team(cache_enabled=True)
    assert status(await ask(http, other, Q)) == "miss" and status(await ask(http, other, REWORDED)) == "hit"


async def test_a_different_system_prompt_model_or_temperature_is_a_different_scope(http, ck):
    await mock(rules=[YES])
    await ask(http, ck, Q)
    for extra in ({"model": "quality"}, {"temperature": 0.9}, {"max_tokens": 50}):
        assert status(await ask(http, ck, Q, **extra)) == "miss"
    r = await http.post(GW + "/v1/chat/completions", headers=bearer(ck), json={
        "model": "auto", "messages": [{"role": "system", "content": "Be rude"}, {"role": "user", "content": Q}]})
    assert status(r) == "miss"


@pytest.mark.parametrize("text", ["where is my order", "mera refund kab aayega", "status of TOM-1001", "call me on 9876543210",
                                  "what is the special today"])
async def test_personal_or_changing_questions_bypass(http, ck, text):
    await ask(http, ck, text)
    assert status(await ask(http, ck, text)) == "bypass"


async def test_tools_history_chaos_and_cache_false_bypass(http, ck):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}]
    await ask(http, ck, Q)
    assert status(await ask(http, ck, Q, tools=tools)) == "bypass"
    assert status(await ask(http, ck, Q, cache=False)) == "bypass"
    assert status(await ask(http, ck, Q, headers={"X-Tomato-Chaos": "fail-provider=groq"})) == "bypass"
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}, {"role": "user", "content": Q}]
    r = await http.post(GW + "/v1/chat/completions", headers=bearer(ck), json={"model": "auto", "messages": msgs})
    assert status(r) == "bypass"


async def test_threshold_is_respected(http):
    k = await new_team(cache_enabled=True, cache_threshold=0.999)
    await mock(rules=[YES])
    await ask(http, k, Q)
    assert status(await ask(http, k, REWORDED)) == "miss" and status(await ask(http, k, Q)) == "hit"


async def test_expired_answers_are_not_used(http, ck):
    from tests.conftest import redis_client
    await mock(rules=[YES])
    await ask(http, ck, Q)
    team = await team_by_key(ck)
    p = await db.pool()
    await p.execute("update cache_entries set expires_at = now() - interval '1 second' where team_id=$1::uuid", team.team_id)
    async for k in redis_client().scan_iter(f"cache:{team.team_id}:*"):
        await redis_client().delete(k)
    assert status(await ask(http, ck, REWORDED)) == "miss"


async def test_cut_answers_are_not_stored(http, ck):
    await ask(http, ck, Q, model="mock-cut", stream=True)
    r = await ask(http, ck, Q, model="mock-cut", stream=True)
    assert status(r) == "miss"


@pytest.mark.parametrize("first,second", [(True, False), (False, True), (True, True)])
async def test_hits_work_across_streamed_and_whole_answers(http, ck, first, second):
    a = await ask(http, ck, Q, stream=first)
    assert await eventually(lambda: _stored(ck))
    b = await ask(http, ck, Q, stream=second)
    assert status(b) == "hit" and _text(a, first) == _text(b, second)
    if second:
        assert b.text.rstrip().endswith("data: [DONE]")


async def _stored(k):
    team = await team_by_key(k)
    return await (await db.pool()).fetchval("select count(*) from cache_entries where team_id=$1::uuid", team.team_id)


def _text(r, stream):
    if not stream:
        return r.json()["choices"][0]["message"]["content"]
    rows = [json.loads(x[6:]) for x in r.text.split("\n\n") if x.startswith("data: {")]
    return "".join((x["choices"] or [{"delta": {}}])[0]["delta"].get("content") or "" for x in rows)


async def test_a_team_without_money_gets_429_even_when_a_cached_answer_exists(http, ck):
    from tomato.common.config_store import publish_team
    await ask(http, ck, Q)
    team = await team_by_key(ck)
    await (await db.pool()).execute("update teams set budget_micro=0 where id=$1::uuid", team.team_id)
    await publish_team(team.team_id)
    assert (await ask(http, ck, Q)).status_code == 429


async def test_a_checked_rewording_is_free_the_next_time(http, ck):
    await mock(rules=[YES])
    await ask(http, ck, Q)
    await ask(http, ck, REWORDED)
    calls, spent = len(await received()), (await budget.usage(await team_by_key(ck)))["spent"]
    r = await ask(http, ck, REWORDED)
    assert status(r) == "hit" and r.headers["x-tomato-cache-reason"] == "exact"
    assert len(await received()) == calls and (await budget.usage(await team_by_key(ck)))["spent"] == spent


async def test_simulated_requests_never_ask_a_real_model(http):
    k = await new_team(cache_enabled=True, allow_mock=True)
    for q in (Q, REWORDED):
        assert (await ask(http, k, q, model="mock-fast")).status_code == 200
    assert {x["provider"] for x in await received()} == {"mock"}


async def test_the_meaning_check_does_not_wait_for_quota(ck):
    await mock({"groq": "busy", "gemini": "busy"})
    ctx = Ctx("tr_wait", await team_by_key(ck), {})
    t = time.perf_counter()
    assert await ask_json(ctx, "cache_check", "s", "u", 1.5) is None and time.perf_counter() - t < 1


async def test_a_slow_embedding_becomes_a_miss_instead_of_a_wait(monkeypatch):
    from tomato.gateway import embed

    def slow(_):
        time.sleep(0.6)
        return [0.0]
    monkeypatch.setattr(embed, "_run", slow)
    monkeypatch.setattr(embed, "_model", object())
    monkeypatch.setattr(embed, "MAX_WAIT_S", 0.15)
    t = time.perf_counter()
    got = await asyncio.gather(*[embed.embed(f"q{i}") for i in range(20)])
    assert got == [None] * 20 and time.perf_counter() - t < 0.4
