import json
import time
import uuid

import pytest

from tests.conftest import _spawn, eventually, mock, new_team, received
from tomato.common import db
from tomato.common.config_store import team_by_key
from tomato.evals import gate
from tomato.evals.runner import start_run
from tomato.evals.scoring import label_of

A, B = "openai/gpt-oss-20b", "gemini-3.1-flash-lite"


def test_a_label_is_found_only_when_it_is_the_only_one():
    labels = ["cold", "late", "missing"]
    assert label_of("Cold.", labels) == "cold" and label_of('{"reason": "late"}', labels) == "late"
    assert label_of("cold or late", labels) is None and label_of("", labels) is None and label_of("scolded", labels) is None


async def setup(n=4, versions=2, live=1):
    team = await team_by_key(await new_team())
    p = await db.pool()
    pid = await p.fetchval("insert into prompts (team_id, name, live_version) values ($1::uuid,'c',$2) returning id", team.team_id, live)
    for v in range(1, versions + 1):
        await p.execute("insert into prompt_versions (prompt_id, version, template, variables, was_live) values ($1,$2,$3,'{text}',$4)",
                        pid, v, f"P{v}: {{{{text}}}}", v == live)
    did = await p.fetchval("insert into datasets (team_id, name, labels) values ($1::uuid,'d','{yes,no}') returning id", team.team_id)
    for i in range(n):
        await p.execute("insert into dataset_items (dataset_id, position, variables, expected) values ($1,$2,$3,'yes')", did, i, {"text": f"item{i}-{uuid.uuid4().hex[:4]}"})
    return team, pid, did


async def finish(run_id, timeout=40):
    p = await db.pool()
    return await eventually(lambda: p.fetchval("select 1 from eval_runs where id=$1 and status in ('done','failed')", run_id), timeout)


async def test_a_run_scores_every_pair_and_never_falls_back(stack):
    team, pid, did = await setup()
    await mock(rules=[{"match": "P1", "reply": "yes", "times": 99}, {"match": "P2", "reply": "no", "times": 99}])
    run = await start_run(team.team_id, pid, did, [1, 2], [A, B])
    assert await finish(run)
    rows = await (await db.pool()).fetch("select * from eval_results where run_id=$1", run)
    assert len(rows) == 16 and all(r["correct"] == (r["version"] == 1) and r["cost_micro"] > 0 and r["latency_ms"] > 0 for r in rows)
    sent = {(r["provider"], r["body"]["model"]) for r in await received()}
    assert sent == {("groq", A), ("gemini", B)}


async def test_a_killed_runner_resumes_without_repeating_items(stack):
    team, pid, did = await setup(n=12)
    await mock({"groq": "slow", "gemini": "slow"}, rules=[{"match": "P", "reply": "yes", "times": 999}])
    run = await start_run(team.team_id, pid, did, [1, 2], [A, B])
    p = await db.pool()
    assert await eventually(lambda: p.fetchval("select count(*) > 2 from eval_results where run_id=$1", run), 20)
    stack["evals"].terminate()
    stack["evals"].wait()
    done = await p.fetchval("select count(*) from eval_results where run_id=$1", run)
    await p.execute("update eval_runs set lease_until = now() where id=$1", run)
    await mock(rules=[{"match": "P", "reply": "yes", "times": 999}])
    stack["evals"] = _spawn(["-m", "tomato.evals.runner"], "evals")
    assert await finish(run) and await p.fetchval("select count(*) from eval_results where run_id=$1", run) == 48
    assert len(await received()) == 48 - done


async def test_a_provider_that_is_down_is_an_error_not_a_wrong_score_from_another_model(stack):
    team, pid, did = await setup(n=1, versions=1)
    await mock({"groq": "bad"}, rules=[{"match": "P1", "reply": "yes", "times": 9}])
    run = await start_run(team.team_id, pid, did, [1], [A, B])
    assert await finish(run)
    rows = {r["model"]: r for r in await (await db.pool()).fetch("select * from eval_results where run_id=$1", run)}
    assert rows[A]["error"] and not rows[A]["correct"] and rows[B]["correct"]


async def test_a_used_up_quota_ends_the_run_at_once_and_says_why(stack):
    """The provider says "try again in 10 minutes": waiting a few seconds, eight times, helps nobody."""
    team, pid, did = await setup(n=3, versions=1)
    await mock({"groq": "quota"}, rules=[{"match": "P1", "reply": "yes", "times": 9}])
    t = time.perf_counter()
    run = await start_run(team.team_id, pid, did, [1], [A, B])
    assert await finish(run) and time.perf_counter() - t < 15
    rows = await (await db.pool()).fetch("select model, error from eval_results where run_id=$1", run)
    assert len(rows) == 6 and all(("quota" in r["error"]) if r["model"] == A else r["error"] is None for r in rows)


async def scored(team, pid, did, right: dict):
    """A finished run with the given number of correct items per (version, model)."""
    p = await db.pool()
    vs, ms = sorted({v for v, _ in right}), sorted({m for _, m in right})
    run = await p.fetchval("""insert into eval_runs (team_id, prompt_id, dataset_id, versions, models, status, finished_at)
                              values ($1::uuid,$2,$3,$4,$5,'done',now()) returning id""", team.team_id, pid, did, vs, ms)
    items = await p.fetch("select id from dataset_items where dataset_id=$1 order by position", did)
    for (v, m), n in right.items():
        for i, it in enumerate(items):
            await p.execute("insert into eval_results (run_id, version, model, item_id, correct) values ($1,$2,$3,$4,$5)", run, v, m, it["id"], i < n)
    return run


@pytest.mark.parametrize("live,new,ok", [((9, 9), (9, 9), True), ((9, 9), (10, 8), True), ((9, 9), (12, 7), False), ((10, 10), (9, 9), False)])
async def test_the_gate_compares_average_and_worst_model(stack, live, new, ok):
    team, pid, did = await setup(n=12)
    await scored(team, pid, did, {(1, A): live[0], (1, B): live[1], (2, A): new[0], (2, B): new[1]})
    allowed, why = await gate.can_promote(pid, 2)
    assert allowed is ok, why
    if not ok:
        assert "%" in why or "worse" in why


async def test_gate_without_a_run_first_version_and_rollback(stack):
    team, pid, did = await setup(n=3)
    assert not (await gate.can_promote(pid, 2))[0]
    p = await db.pool()
    await p.execute("update prompt_versions set was_live=true where prompt_id=$1 and version=2", pid)
    assert (await gate.can_promote(pid, 2))[0]
    team, pid, did = await setup(n=3, live=None)
    assert not (await gate.can_promote(pid, 1))[0]
    await scored(team, pid, did, {(1, A): 1})
    assert (await gate.can_promote(pid, 1))[0] and not (await gate.can_promote(pid, 9))[0]


async def test_promotion_is_logged_and_an_override_needs_a_reason(stack):
    team, pid, did = await setup(n=3)
    from tomato.common.errors import ApiError
    for reason in (None, "", "  "):
        with pytest.raises(ApiError):
            await gate.promote(pid, 2, "admin", reason)
    await gate.promote(pid, 2, "admin", "hotfix for a wrong price")
    p = await db.pool()
    assert await p.fetchval("select live_version from prompts where id=$1", pid) == 2
    log = await p.fetchrow("select * from audit_log where target=$1 order by id desc limit 1", str(pid))
    assert log["detail"]["override_reason"] == "hotfix for a wrong price" and json.dumps(log["detail"])
