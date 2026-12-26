import json

from tests.conftest import ask, eventually, mock, new_team, received
from tomato.common import db
from tomato.common.config_store import publish_team, team_by_key


async def shadowed(pct=100, model="gemini-3.5-flash-lite"):
    key = await new_team()
    team = await team_by_key(key)
    await (await db.pool()).execute("update routes set shadow_model=$2, shadow_pct=$3 where team_id=$1::uuid and name='default'", team.team_id, model, pct)
    await publish_team(team.team_id)
    return key, team


async def test_a_copy_is_compared_after_the_answer(http):
    key, team = await shadowed()
    r = await ask(http, key, text="shadow me, 9876543210", stream=True)
    assert r.headers["x-tomato-provider"] == "groq"
    p = await db.pool()
    row = await eventually(lambda: p.fetchrow("select * from shadow_results where team_id=$1::uuid", team.team_id))
    assert row["shadow_model"] == "gemini-3.5-flash-lite" and row["agreement"] == 1.0 and row["shadow_cost"] > 0 and row["primary_cost"] > 0
    assert "9876543210" not in json.dumps([x["body"] for x in await received()])


async def test_a_dead_candidate_changes_nothing_for_the_user(http):
    key, team = await shadowed()
    await mock({"gemini": "bad"})
    r = await ask(http, key, text="hello")
    assert r.status_code == 200 and r.elapsed.total_seconds() < 2
    p = await db.pool()
    row = await eventually(lambda: p.fetchrow("select * from shadow_results where team_id=$1::uuid", team.team_id))
    assert row["error"] and row["shadow_output"] is None


async def test_no_shadow_means_no_extra_calls(http, key):
    await ask(http, key)
    assert len(await received()) == 1
