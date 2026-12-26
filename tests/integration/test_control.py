import datetime as dt
import json
import uuid

import httpx
import pytest

from tests.conftest import CTL, GW, ask, bearer, eventually, new_team
from tomato.common import db
from tomato.common.config_store import team_by_key
from tomato.control import metrics

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
API = CTL + "/api/admin"


async def login(role):
    c = httpx.AsyncClient(timeout=30)
    r = await c.post(API + "/login", json={"role": role, "password": f"{role}-pw"})
    assert r.status_code == 200
    c.headers["X-CSRF"] = r.json()["csrf"]
    return c


@pytest.fixture
async def admin(stack):
    c = await login("admin")
    yield c
    await c.aclose()


@pytest.fixture
async def judge(stack):
    c = await login("judge")
    yield c
    await c.aclose()


async def add_trace(team_id, ts, status=200, latency=100, model="openai/gpt-oss-20b", provider="groq", cost=0, sim=False, cache="miss", purpose="answer", **kw):
    p, tid = await db.pool(), "tr_" + uuid.uuid4().hex
    cols = {"trace_id": tid, "ts": ts, "team_id": team_id, "status": status, "latency_ms": latency, "ttft_ms": latency, "overhead_ms": 5.0,
            "model": model, "provider": provider, "cost_micro": cost, "simulated": sim, "cache_status": cache, "purpose": purpose, **kw}
    await p.execute(f"insert into traces ({','.join(cols)}) values ({','.join(f'${i+1}' for i in range(len(cols)))})", *cols.values())
    if cost:
        await p.execute("""insert into usage_ledger values ($1,$2,$3::uuid,$4,'2020-01',$5,$6,'answer',10,5,$7,'provider')""",
                        uuid.uuid4().hex, tid, team_id, ts, provider, model, cost)
    return tid


async def test_metrics_match_numbers_worked_out_by_hand(stack):
    a, b = [(await team_by_key(await new_team(name=n + uuid.uuid4().hex[:5]))) for n in ("A", "B")]
    day = dt.datetime(2020, 1, 15, 0, 0, tzinfo=IST)
    for i in range(1, 101):
        await add_trace(a.team_id, day + dt.timedelta(minutes=i), latency=i * 10, status=500 if i <= 5 else 200, cost=1000, cache="hit" if i > 90 else "miss")
    await add_trace(b.team_id, day + dt.timedelta(hours=23, minutes=59), latency=10, cost=7_000_000)
    await add_trace(b.team_id, day - dt.timedelta(seconds=1), latency=99999, cost=1)         # 14 January in IST
    await add_trace(b.team_id, day + dt.timedelta(hours=1), latency=99999, sim=True, provider="mock", cost=5_000_000)
    w = (day, day + dt.timedelta(days=1))
    t = await metrics.totals(w)
    assert t["requests"] == 101 and t["errors"] == 5 and t["p50_ms"] == 500 and 940 <= t["p95_ms"] <= 960
    assert t["cache_hits"] == 10 and t["spend_micro"] == 7_100_000
    spend = await metrics.spend_by_team(w)
    assert [(s["team"], s["spend_micro"]) for s in spend] == [(b.name, 7_000_000), (a.name, 100_000)]


def test_yesterday_is_a_calendar_day_in_india():
    now = dt.datetime(2026, 12, 26, 19, 0, tzinfo=dt.timezone.utc)                       # already 27 December in IST
    a, b = metrics.window("yesterday", now)
    assert (a.isoformat(), b.isoformat()) == ("2026-12-26T00:00:00+05:30", "2026-12-27T00:00:00+05:30")
    with pytest.raises(ValueError):
        metrics.window("last century", now)


async def test_nothing_is_readable_without_a_login(http):
    for path in ("/overview", "/teams", "/traces", "/reviews", "/prompts"):
        assert (await http.get(API + path)).status_code == 401
    r = await http.post(API + "/login", json={"role": "admin", "password": "wrong"})
    assert r.status_code == 401
    assert (await http.get(API + "/teams", headers={"Cookie": "tomato_session=forged"})).status_code == 401


async def test_a_change_without_the_csrf_token_is_403(admin):
    r = await admin.post(API + "/teams", json={"name": "x"}, headers={"X-CSRF": "nope"})
    assert r.status_code == 403


async def test_a_new_key_is_shown_once_and_only_its_hash_is_stored(admin, http):
    d = (await admin.post(API + "/teams", json={"name": "Growth " + uuid.uuid4().hex[:4], "budget_inr": 10, "rpm": 30})).json()
    assert d["api_key"].startswith("tmk_") and (await ask(http, d["api_key"])).status_code == 200
    listed = (await admin.get(API + "/teams")).text
    assert d["api_key"] not in listed and d["api_key"][:10] in listed
    assert await (await db.pool()).fetchval("select count(*) from api_keys where key_hash=$1 or prefix=$1", d["api_key"]) == 0


async def test_budget_and_route_changes_reach_the_gateway_at_once(admin, http):
    d = (await admin.post(API + "/teams", json={"name": "t" + uuid.uuid4().hex[:4]})).json()
    assert (await ask(http, d["api_key"])).headers["x-tomato-model"] == "openai/gpt-oss-20b"
    r = await admin.patch(f"{API}/teams/{d['team_id']}/routes/default", json={"policy": "best_quality"})
    assert r.status_code == 200 and (await ask(http, d["api_key"], text="another")).headers["x-tomato-model"] == "gemini-3.5-flash-lite"
    await admin.patch(f"{API}/teams/{d['team_id']}", json={"budget_inr": 0})
    assert (await ask(http, d["api_key"])).status_code == 429


async def test_a_revoked_key_stops_working_at_once(admin, http):
    d = (await admin.post(API + "/teams", json={"name": "t" + uuid.uuid4().hex[:4]})).json()
    extra = (await admin.post(f"{API}/teams/{d['team_id']}/keys", json={"label": "ci"})).json()
    assert (await ask(http, extra["api_key"])).status_code == 200
    assert (await admin.delete(f"{API}/keys/{extra['key_id']}")).status_code == 200
    assert (await ask(http, extra["api_key"])).status_code == 401 and (await ask(http, d["api_key"])).status_code == 200


async def test_a_judge_gets_three_small_teams_and_only_those(judge, admin):
    mine = [await judge.post(API + "/teams", json={"name": f"j{i}", "budget_inr": 9999}) for i in range(4)]
    assert [r.status_code for r in mine] == [200, 200, 200, 403]
    teams = {t["id"]: t for t in (await judge.get(API + "/teams")).json()["teams"]}
    own = mine[0].json()["team_id"]
    assert teams[own]["budget_micro"] == 20_000_000 and teams[own]["can_edit"]
    assert (await judge.patch(f"{API}/teams/{own}", json={"budget_inr": 500})).json()["budget_micro"] == 20_000_000
    other = (await admin.post(API + "/teams", json={"name": "shared"})).json()["team_id"]
    for r in (await judge.patch(f"{API}/teams/{other}", json={"rpm": 1}), await judge.post(f"{API}/teams/{other}/keys", json={}),
              await judge.patch(f"{API}/teams/{other}/routes/default", json={"policy": "fastest"}),
              await judge.patch(f"{API}/models/openai%2Fgpt-oss-20b", json={"quality": 1})):
        assert r.status_code == 403


async def test_a_judge_cannot_read_the_text_of_other_visitors(judge, admin, http):
    key = await new_team(name="eval-x", kind="eval")
    r = await ask(http, key, text="private words")
    tid = r.headers["x-tomato-trace-id"]
    assert await eventually(lambda: (_ for _ in ()).throw(StopIteration) if False else _exists(tid))
    seen = (await judge.get(f"{API}/traces/{tid}")).json()
    assert seen["trace"]["status"] == 200 and seen["trace"]["input"] is None and seen["trace"]["text_hidden"]
    assert "private words" in json.dumps((await admin.get(f"{API}/traces/{tid}")).json())
    mine = (await http.get(f"{GW}/v1/traces/{tid}", headers=bearer(key))).json()
    assert mine["input"][0]["content"] == "private words"


async def _exists(tid):
    return await (await db.pool()).fetchval("select 1 from traces where trace_id=$1", tid)


async def test_the_trace_page_shows_attempts_charges_and_child_calls(admin, http):
    key = await new_team(cache_enabled=True)
    r = await ask(http, key, text="hello world", headers={"X-Tomato-Chaos": "fail-provider=groq"})
    tid = r.headers["x-tomato-trace-id"]
    assert await eventually(lambda: _exists(tid))
    d = await eventually(lambda: _detail(admin, tid))
    assert [a["ok"] for a in d["trace"]["attempts"]][-1] and d["charges"][0]["cost_micro"] == d["trace"]["cost_micro"]


async def _detail(c, tid):
    d = (await c.get(f"{API}/traces/{tid}")).json()
    return d if d["charges"] else None


async def test_prompt_versions_evals_and_the_gate_through_the_api(admin):
    t = (await admin.post(API + "/teams", json={"name": "p" + uuid.uuid4().hex[:4], "with_sample": True})).json()["team_id"]
    ps = (await admin.get(API + "/prompts", params={"team_id": t})).json()
    p = ps["prompts"][0]
    assert p["live_version"] == 1 and len(ps["datasets"][0]["items"]) == 12
    v = (await admin.post(API + "/prompts", json={"team_id": t, "name": p["name"], "template": "Say cold. {{message}}"})).json()
    assert v["version"] == len(p["versions"]) + 1
    r = await admin.post(f"{API}/prompts/{p['id']}/promote", json={"version": v["version"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "gate_refused"
    r = await admin.post(f"{API}/prompts/{p['id']}/promote", json={"version": v["version"], "override_reason": "testing"})
    assert r.status_code == 200
    run = (await admin.post(API + "/evals", json={"prompt_id": p["id"], "dataset_id": ps["datasets"][0]["id"], "versions": [1], "models": ["openai/gpt-oss-20b"]})).json()
    d = await eventually(lambda: _run_done(admin, run["run_id"]), 25)
    assert d["summary"][0]["items"] == 12


async def _run_done(c, rid):
    d = (await c.get(f"{API}/evals/{rid}")).json()
    return d if d["run"]["status"] == "done" else None


async def test_experiments_refuse_unproven_versions_and_report_each_arm(admin, http):
    d = (await admin.post(API + "/teams", json={"name": "x" + uuid.uuid4().hex[:4], "with_sample": True})).json()
    body = {"team_id": d["team_id"], "route": "default", "name": "models", "split": 50, "arm_a": {"model": "openai/gpt-oss-20b"}, "arm_b": {"prompt_version": 2}}
    assert (await admin.post(API + "/experiments", json=body)).status_code == 409
    body["arm_b"] = {"model": "gemini-3.1-flash-lite"}
    eid = (await admin.post(API + "/experiments", json=body)).json()["id"]
    traces = [(await ask(http, d["api_key"], text=f"q{i}", user=f"u{i}")).headers["x-tomato-trace-id"] for i in range(12)]
    assert await eventually(lambda: _exists(traces[-1]))
    for t in traces:
        await eventually(lambda t=t: _exists(t))
        await http.post(GW + "/v1/feedback", headers=bearer(d["api_key"]), json={"trace_id": t, "score": 1})
    e = next(x for x in (await admin.get(API + "/experiments")).json()["experiments"] if x["id"] == eid)
    assert e["results"]["A"]["requests"] + e["results"]["B"]["requests"] == 12
    assert e["results"]["A"]["thumbs_up_rate"] == 1.0 and e["results"]["A"]["p95_ms"] > 0


async def test_a_person_decides_a_waiting_refund(admin, judge):
    from tomato.agent import ledger
    c = await ledger.new_customer("s-" + uuid.uuid4().hex)
    big = next(o for o in await ledger.orders(c) if o.key == "big")
    r = await ledger.issue(c, big.id, [1], "missing")
    waiting = (await admin.get(API + "/reviews")).json()["reviews"]
    assert any(x["id"] == r.id for x in waiting)
    assert (await admin.post(f"{API}/reviews/{r.id}", json={"approve": True})).status_code == 200
    assert (await admin.post(f"{API}/reviews/{r.id}", json={"approve": False})).status_code == 409


async def test_overview_has_every_panel(admin, http, key):
    await ask(http, key)
    d = (await admin.get(API + "/overview", params={"period": "today"})).json()
    assert {"totals", "spend_by_team", "series", "models", "providers", "cache", "pipeline"} <= set(d)
    assert {p["name"] for p in d["providers"]} == {"groq", "gemini"}
    assert (await admin.get(API + "/overview", params={"period": "nonsense"})).status_code == 400
