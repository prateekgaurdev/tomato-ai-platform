import asyncio
import json
import time
import uuid

from tests.conftest import ENV, GW, _spawn, ask, bearer, eventually, mock, new_team, redis_client
from tomato.common import db
from tomato.common.config_store import team_by_key
from tomato.gateway import budget


async def get(trace_id):
    return await (await db.pool()).fetchrow("select * from traces where trace_id=$1", trace_id)


async def test_a_trace_has_the_whole_story(http, key):
    await mock({"groq": "down"})
    r = await ask(http, key, text="call 9876543210")
    t = await eventually(lambda: get(r.headers["x-tomato-trace-id"]))
    assert t["status"] == 200 and t["fallback"] and t["provider"] == "gemini" and t["policy"] == "cheapest"
    assert [a["ok"] for a in t["attempts"]] == [False, False, True]
    assert t["cost_micro"] > 0 and t["latency_ms"] >= t["ttft_ms"] > 0 and t["overhead_ms"] < t["latency_ms"]
    assert t["redactions"] == {"PHONE": 1} and t["input"][0]["content"] == "call [PHONE_1]"


async def test_refused_requests_are_traced_too(http):
    k = await new_team(budget_micro=0)
    r = await ask(http, k)
    t = await eventually(lambda: get(r.headers["x-tomato-trace-id"]))
    assert t["status"] == 429 and t["error_code"] == "budget_exceeded"


async def test_requests_succeed_while_the_worker_is_down_and_traces_catch_up(http, key, stack):
    stack["worker"].terminate()
    stack["worker"].wait()
    r = await ask(http, key)
    assert r.status_code == 200
    await asyncio.sleep(0.5)
    assert await get(r.headers["x-tomato-trace-id"]) is None
    stack["worker"] = _spawn(["-m", "tomato.worker.main"], "worker")
    assert await eventually(lambda: get(r.headers["x-tomato-trace-id"]), 20)


async def test_the_same_event_twice_gives_one_row(http, key):
    team = await team_by_key(key)
    cid, tid = uuid.uuid4().hex, "tr_dup" + uuid.uuid4().hex
    charge = {"charge_id": cid, "trace_id": tid, "team_id": team.team_id, "ts": time.time(), "period_key": "2026-12", "provider": "groq",
              "model": "m", "purpose": "answer", "prompt_tokens": 1, "completion_tokens": 1, "cost_micro": 5, "source": "provider"}
    for _ in range(3):
        await redis_client().xadd("charges", {"d": json.dumps(charge)})
    p = await db.pool()
    assert await eventually(lambda: p.fetchval("select count(*) from usage_ledger where charge_id=$1", cid))
    await asyncio.sleep(0.5)
    assert await p.fetchval("select count(*) from usage_ledger where charge_id=$1", cid) == 1


async def test_a_poison_event_goes_to_the_dead_letter_stream_and_does_not_block_others(http, key):
    r0 = redis_client()
    before = await r0.xlen("dead")
    await r0.xadd("traces", {"d": "{broken"})
    r = await ask(http, key)
    assert await eventually(lambda: get(r.headers["x-tomato-trace-id"]))

    async def dead():
        return await r0.xlen("dead") > before
    assert await eventually(dead, 25)


async def test_ledger_total_equals_the_live_counter(http, key):
    await asyncio.gather(*[ask(http, key, text=f"q{i}", stream=bool(i % 2)) for i in range(20)])
    team, p = await team_by_key(key), await db.pool()

    async def same():
        want = (await budget.usage(team))["spent"]
        return want and want == await p.fetchval("select sum(cost_micro)::bigint from usage_ledger where team_id=$1::uuid", team.team_id)
    assert await eventually(same)


async def test_feedback_only_from_the_team_that_owns_the_trace(http, key):
    from tests.conftest import GW
    r = await ask(http, key)
    tid = r.headers["x-tomato-trace-id"]
    await eventually(lambda: get(tid))
    other = await new_team()
    assert (await http.post(GW + "/v1/feedback", headers=bearer(other), json={"trace_id": tid, "score": 1})).status_code == 404
    assert (await http.post(GW + "/v1/feedback", headers=bearer(key), json={"trace_id": tid, "score": 5})).status_code == 400
    assert (await http.post(GW + "/v1/feedback", headers=bearer(key), json={"trace_id": tid, "score": -1})).status_code == 200


async def test_a_refused_or_failed_simulated_call_is_still_marked_simulated(http):
    broke = await new_team(budget_micro=0)
    key = await new_team()
    pinned = {**bearer(ENV["INTERNAL_KEY"]), "X-Tomato-On-Behalf": (await team_by_key(key)).team_id, "X-Tomato-Pin": "1"}
    refused = await ask(http, broke, model="mock-fast")
    failed = await http.post(GW + "/v1/chat/completions", headers=pinned, json={"model": "mock-down", "messages": [{"role": "user", "content": "hi"}]})
    assert (refused.status_code, failed.status_code) == (429, 503)
    p = await db.pool()
    for r in (refused, failed):
        row = await eventually(lambda r=r: p.fetchrow("select simulated from traces where trace_id=$1", r.headers["x-tomato-trace-id"]))
        assert row["simulated"]


async def test_a_huge_request_leaves_a_small_trace(http, key):
    r = await ask(http, key, text="start " + "word " * 300_000 + "end")
    t = await eventually(lambda: get(r.headers["x-tomato-trace-id"]))
    assert r.status_code == 200 and t["input"][0]["content"].startswith("start word") and len(json.dumps(t["input"])) < 70_000


def test_trace_input_keeps_the_newest_messages_and_every_role():
    from tomato.gateway.trace import short
    small = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]}]
    assert short(small) == small
    many = [{"role": "system", "content": "s" * 50_000}, *[{"role": "user", "content": f"{i} " + "x" * 5_000} for i in range(400)]]
    got = short(many)
    assert len(json.dumps(got)) < 70_000 and got[-1]["content"].startswith("399 ") and got[0]["role"] == "system"
    calls = [{"role": "assistant", "content": None, "tool_calls": [{"id": "c", "function": {"name": "f", "arguments": "y" * 900_000}}]}]
    assert len(json.dumps(short(calls))) < 70_000


def test_a_huge_request_is_not_copied_to_the_shadow_model():
    from types import SimpleNamespace

    from tomato.gateway import trace
    from tomato.gateway.context import Ctx
    for size, copies in ((100, 1), (900_000, 0)):
        while not trace._queue.empty():
            trace._queue.get_nowait()
        ctx = Ctx("tr_x", SimpleNamespace(team_id="t"), {"messages": [{"role": "user", "content": "x" * size}]}, shadow={"model": "m", "pct": 100},
                  model=SimpleNamespace(name="openai/gpt-oss-20b"))
        trace.shadow(ctx, "ok")
        assert trace._queue.qsize() == copies


async def test_old_rows_are_deleted(http, key):
    from tomato.worker.main import tidy
    p, ids = await db.pool(), []
    for status, days in ((200, 50), (200, 10), (429, 3), (429, 1)):
        ids.append("tr_old" + uuid.uuid4().hex)
        await p.execute("insert into traces (trace_id, ts, team_id, status) values ($1, now() - make_interval(days => $2), $3::uuid, $4)",
                        ids[-1], days, (await team_by_key(key)).team_id, status)
    sid = "s-" + uuid.uuid4().hex
    await p.execute("insert into shop.agent_steps (session_id, seq, message, created_at) values ($1, 1, '{}', now() - interval '8 days'), ($1, 2, '{}', now())", sid)
    await tidy()
    assert [bool(await get(i)) for i in ids] == [False, True, False, True]
    assert await p.fetchval("select array_agg(seq) from shop.agent_steps where session_id=$1", sid) == [2]
