import json

import pytest

from tests.conftest import GW, ask, bearer, eventually, mock, new_team, received
from tomato.common import db
from tomato.common.config_store import publish_team, team_by_key
from tomato.gateway.experiments import assign


async def make_prompt(team_id, name, templates, live=1):
    p = await db.pool()
    pid = await p.fetchval("insert into prompts (team_id, name, live_version) values ($1::uuid,$2,$3) returning id", team_id, name, live)
    for i, t in enumerate(templates, 1):
        await p.execute("insert into prompt_versions (prompt_id, version, template, variables) values ($1,$2,$3,$4)", pid, i, t, ["who"])
    return pid


async def with_ref(http, key, **ref):
    return await http.post(GW + "/v1/chat/completions", headers=bearer(key),
                           json={"model": "auto", "prompt_ref": ref, "messages": [{"role": "user", "content": "go"}]})


def system_text(rows):
    return rows[-1]["body"]["messages"][0]["content"]


async def test_live_version_is_used_and_a_promotion_needs_no_deploy(http, key):
    from tomato.gateway.prompts import publish_prompt
    team = await team_by_key(key)
    pid = await make_prompt(team.team_id, "greet", ["V1 hello {{who}}", "V2 namaste {{ who }}"])
    r = await with_ref(http, key, name="greet", variables={"who": "Asha"})
    assert r.status_code == 200 and system_text(await received()) == "V1 hello Asha"
    await with_ref(http, key, name="greet", version=2, variables={"who": "Asha"})
    assert system_text(await received()) == "V2 namaste Asha"
    await (await db.pool()).execute("update prompts set live_version=2 where id=$1", pid)
    await publish_prompt(team.team_id, "greet")
    await with_ref(http, key, name="greet", variables={"who": "Asha"})
    assert system_text(await received()) == "V2 namaste Asha"


async def test_prompt_mistakes_are_clear_400s(http, key):
    team = await team_by_key(key)
    await make_prompt(team.team_id, "p", ["{{who}}"])
    r = await with_ref(http, key, name="p")
    assert r.status_code == 400 and "who" in r.json()["error"]["message"]
    for ref in ({"name": "none"}, {"name": "p", "version": 9, "variables": {"who": "x"}}, {}):
        assert (await with_ref(http, key, **ref)).status_code == 400
    assert (await with_ref(http, await new_team(), name="p", variables={"who": "x"})).status_code == 400   # another team's prompt


async def test_prompt_variables_are_redacted_and_checked_for_topics(http):
    key = await new_team(blocked_topics=["politics"])
    team = await team_by_key(key)
    await make_prompt(team.team_id, "p", ["{{who}}"])
    r = await with_ref(http, key, name="p", variables={"who": "tell me about politics"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic"


def test_assignment_is_stable_and_fair():
    arms = [assign("exp", f"user{i}", 50) for i in range(1000)]
    assert arms == [assign("exp", f"user{i}", 50) for i in range(1000)] and 450 <= arms.count("B") <= 550
    assert {assign("e", str(i), 0) for i in range(50)} == {"A"} and {assign("e", str(i), 100) for i in range(50)} == {"B"}


async def experiment(key, a, b, split=50):
    team = await team_by_key(key)
    eid = await (await db.pool()).fetchval(
        "insert into experiments (team_id, route, name, split, arm_a, arm_b) values ($1::uuid,'default','t',$2,$3,$4) returning id",
        team.team_id, split, a, b)
    await publish_team(team.team_id)
    return str(eid)


async def test_the_same_user_stays_in_one_arm_and_each_arm_uses_its_model(http, key):
    await experiment(key, {"model": "openai/gpt-oss-20b"}, {"model": "gemini-3.5-flash-lite"})
    got = {}
    for u in range(12):
        got[u] = {(await ask(http, key, user=f"u{u}")).headers["x-tomato-model"] for _ in range(2)}
    assert all(len(v) == 1 for v in got.values()) and len(set.union(*got.values())) == 2


async def test_arms_can_differ_by_prompt_version_and_are_recorded(http, key):
    team = await team_by_key(key)
    await make_prompt(team.team_id, "greet", ["V1 {{who}}", "V2 {{who}}"])
    eid = await experiment(key, {"prompt_version": 1}, {"prompt_version": 2}, split=100)
    r = await with_ref(http, key, name="greet", variables={"who": "x"})
    assert system_text(await received()) == "V2 x"
    p = await db.pool()
    t = await eventually(lambda: p.fetchrow("select arm, experiment_id, prompt_version from traces where trace_id=$1",
                                            r.headers["x-tomato-trace-id"]))
    assert (t["arm"], str(t["experiment_id"]), t["prompt_version"]) == ("B", eid, 2)


async def test_arms_never_share_cached_answers(http):
    key = await new_team(cache_enabled=True)
    eid = await experiment(key, {"model": "openai/gpt-oss-20b"}, {"model": "openai/gpt-oss-120b"})
    a = next(f"u{i}" for i in range(99) if assign(eid, f"u{i}", 50) == "A")
    b = next(f"u{i}" for i in range(99) if assign(eid, f"u{i}", 50) == "B")
    q = "What is a cloud kitchen?"
    assert (await ask(http, key, q, user=a)).headers["x-tomato-cache"] == "miss"
    assert (await ask(http, key, q, user=b)).headers["x-tomato-cache"] == "miss"
    assert (await ask(http, key, q, user=a)).headers["x-tomato-cache"] == "hit"


async def test_a_named_model_is_not_part_of_an_experiment(http, key):
    await experiment(key, {"model": "gemini-3.5-flash-lite"}, {"model": "gemini-3.5-flash-lite"})
    assert (await ask(http, key, model="openai/gpt-oss-120b")).headers["x-tomato-model"] == "openai/gpt-oss-120b"
