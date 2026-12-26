import asyncpg
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import CTL, ENV, ask, eventually, mock, new_team, received
from tests.integration.test_control import API, login
from tomato.control import metrics


async def call(name, **args):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer mcp-test"}, timeout=httpx2.Timeout(20)) as h:
        async with Client(streamable_http_client(CTL + "/mcp", http_client=h)) as c:
            if name is None:
                return [t.name for t in (await c.list_tools()).tools]
            r = await c.call_tool(name, args)
            return r.structured_content, r.is_error


async def test_lists_the_tools(stack):
    assert set(await call(None)) == {"top_spenders", "team_usage", "provider_health", "recent_errors", "get_trace"}


async def test_top_spenders_matches_the_ledger(http):
    key = await new_team(name="Big spender")
    await ask(http, key, text="hello")

    async def match():
        got, err = await call("top_spenders", period="today")
        want = await metrics.spend_by_team(metrics.window("today"))
        return not err and [x["team"] for x in got["result"]] == [w["team"] for w in want][:5] and want
    assert await eventually(match)


async def test_a_bad_period_is_a_readable_error_and_a_trace_can_be_read(http, key):
    _, err = await call("top_spenders", period="last century")
    assert err
    tid = (await ask(http, key)).headers["x-tomato-trace-id"]

    async def got():
        d, e = await call("get_trace", trace_id=tid)
        return not e and d
    d = await eventually(got)
    assert d["status"] == 200 and d["attempts"] and "private" not in d


async def test_no_token_or_a_wrong_one_is_401(http):
    for h in ({}, {"Authorization": "Bearer nope"}):
        r = await http.post(CTL + "/mcp", headers={**h, "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401


async def test_the_database_role_cannot_write_or_read_keys(stack):
    c = await asyncpg.connect(ENV["DATABASE_URL_RO"])
    try:
        assert await c.fetchval("select count(*) >= 0 from traces")
        with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
            await c.execute("delete from traces")
        await c.execute("set default_transaction_read_only = off")          # even then, the grants stop it
        for sql in ("delete from traces", "update teams set rpm=1", "create table x (a int)", "select key_hash from api_keys", "select * from shop.agent_steps"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await c.execute(sql)
    finally:
        await c.close()


async def test_ask_the_platform_answers_from_the_same_functions(http):
    key = await new_team(name="Search team")
    await ask(http, key, text="hello")
    await mock(rules=[{"match": "Which team spent the most", "reply": {"tool_calls": [{"id": "c1", "type": "function",
                       "function": {"name": "top_spenders", "arguments": '{"period": "today"}'}}]}},
                      {"match": "spend_inr", "reply": "See the table."}])
    c = await login("judge")
    r = (await c.post(API + "/ask", json={"question": "Which team spent the most today?"})).json()
    await c.aclose()
    assert r["answer"] == "See the table." and r["used"][0]["tool"] == "top_spenders" and r["used"][0]["result"]
    assert "spend_inr" in str((await received())[-1]["body"])


async def test_a_judge_can_see_the_token_to_connect_a_client(stack):
    from tests.integration.test_control import login
    c = await login("judge")
    assert (await c.get(CTL + "/api/admin/me")).json()["mcp_token"] == ENV["MCP_TOKEN"]
