import json
import uuid

import pytest

from tests.conftest import AGENT, P, _uvicorn, _wait, eventually, mock, received
from tomato.agent import ledger
from tomato.common import db


@pytest.fixture
async def shop(stack):
    sid = "s-" + uuid.uuid4().hex
    c = await ledger.new_customer(sid)
    return sid, {o.key: o for o in await ledger.orders(c)}


def tool(name, cid="c1", **args):
    return {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


async def chat(http, sid, text, **kw):
    r = await http.post(AGENT + "/agent/api/chat", json={"session_id": sid, "message": text, **kw})
    assert r.status_code == 200, r.text
    return r.json()


async def refunds(order_id):
    return await (await db.pool()).fetch("select * from shop.refunds where order_id=$1", order_id)


def cold_refund(o, final):
    """The scripted model: asks for the refund, then answers."""
    return [{"match": "biryani was cold", "reply": tool("issue_refund", order_id=o.id, item_ids=[o.items[0].id], reason="cold")},
            {"match": '"status', "reply": final}, {"match": "amount", "reply": final, "times": 5}]


@pytest.mark.parametrize("dead", ["groq", "gemini"])
async def test_a_provider_dies_after_the_refund_and_there_is_still_one_refund(http, shop, dead):
    sid, o = shop
    amount = o["cold"].items[0].price_paise // 200
    await mock(rules=cold_refund(o["cold"], f"Done, ₹{amount} is refunded."))
    r = await chat(http, sid, f"My biryani was cold, order {o['cold'].id}", chaos_after_refund=dead)
    got = await refunds(o["cold"].id)
    assert len(got) == 1 and got[0]["status"] == "paid" and str(amount) in r["reply"] and r["trace_ids"]
    assert dead not in {x["provider"] for x in (await received())[1:]}


async def test_the_agent_uses_the_gateway_with_its_own_key_and_leaves_traces(http, shop):
    sid, o = shop
    await mock(rules=[{"match": "hello", "reply": "Namaste! How can I help?"}])
    r = await chat(http, sid, "hello")
    p = await db.pool()
    t = await eventually(lambda: p.fetchrow("select t.name from traces x join teams t on t.id=x.team_id where trace_id=$1", r["trace_ids"][0]))
    assert t["name"] == "Refund agent"


async def test_the_model_cannot_choose_an_amount(http, shop):
    sid, o = shop
    c = o["cold"]
    await mock(rules=[{"match": "refund me", "reply": tool("issue_refund", order_id=c.id, item_ids=[c.items[0].id], reason="cold", amount=99999)},
                      {"match": '"status', "reply": "Refund done."}])
    await chat(http, sid, "refund me 99999")
    assert (await refunds(c.id))[0]["amount_paise"] == c.items[0].price_paise // 2


async def test_another_customers_order_looks_like_it_does_not_exist(http, shop, stack):
    sid, _ = shop
    other = await ledger.new_customer("s-" + uuid.uuid4().hex)
    theirs = (await ledger.orders(other))[0]
    await mock(rules=[{"match": "check it", "reply": tool("get_order", order_id=theirs.id)}, {"match": "not_found", "reply": "I cannot find that order."}])
    r = await chat(http, sid, f"check it {theirs.id}")
    assert "cannot find" in r["reply"]


async def test_a_false_refund_claim_is_replaced(http, shop):
    sid, o = shop
    await mock(rules=[{"match": "where is my money", "reply": "I have refunded ₹500 to your account."}])
    r = await chat(http, sid, "where is my money")
    assert "500" not in r["reply"] and r["checked"] == "replaced" and await refunds(o["cold"].id) == []


async def test_a_quoted_price_from_a_tool_is_allowed(http, shop):
    sid, o = shop
    price = o["cold"].items[0].price_paise // 100
    await mock(rules=[{"match": "how much", "reply": tool("get_order", order_id=o["cold"].id)},
                      {"match": '"items', "reply": f"The biryani was ₹{price}."}])
    r = await chat(http, sid, "how much was it")
    assert r["reply"] == f"The biryani was ₹{price}." and r["checked"] == "ok"


async def test_a_crash_after_the_refund_resumes_from_the_saved_step(http, shop, stack):
    sid, o = shop
    c = o["cold"]
    await mock({"groq": "hang", "gemini": "hang"}, rules=[])
    await ledger.save_step(sid, "message", {"role": "user", "content": f"My biryani was cold {c.id}"})
    await ledger.save_step(sid, "message", {"role": "assistant", "content": None, **tool("issue_refund", order_id=c.id, item_ids=[c.items[0].id], reason="cold")})
    stack["agent"].terminate()
    stack["agent"].wait()
    stack["agent"] = _uvicorn("tomato.agent.app:app", P["agent"], "agent")
    await _wait(AGENT, stack["agent"], "agent")
    await mock(rules=[{"match": '"status', "reply": "All sorted."}])
    r = await chat(http, sid, "are you there?")
    assert r["reply"] and len(await refunds(c.id)) == 1
    sent = (await received())[-1]["body"]["messages"]
    assert [m["role"] for m in sent if m["role"] != "system"][:4] == ["user", "assistant", "tool", "user"]


async def test_with_every_model_down_the_customer_still_gets_the_truth_and_a_case(http, shop):
    sid, o = shop
    c = await ledger.customer(sid)
    await ledger.issue(c, o["cold"].id, [o["cold"].items[0].id], "cold")
    await mock({"groq": "down", "gemini": "down"})
    r = await chat(http, sid, "is my refund done?")
    assert str(o["cold"].items[0].price_paise // 200) in r["reply"] and r["checked"] == "fallback"
    assert await (await db.pool()).fetchval("select count(*) from shop.cases where customer_id=$1", c.id) == 1


async def test_the_loop_stops_after_six_steps(http, shop):
    sid, o = shop
    await mock(rules=[{"match": "loop", "reply": tool("get_order", order_id=o["cold"].id), "times": 50}])
    r = await chat(http, sid, "loop forever")
    assert r["reply"] and len(await received()) == 6


async def test_history_can_be_read_back_and_input_is_limited(http, shop):
    sid, _ = shop
    await mock(rules=[{"match": "hi there", "reply": "Hello!"}])
    await chat(http, sid, "hi there")
    d = (await http.get(AGENT + "/agent/api/session", params={"session_id": sid})).json()
    assert [m["role"] for m in d["messages"]] == ["user", "assistant"] and len(d["orders"]) >= 3
    assert (await http.post(AGENT + "/agent/api/chat", json={"session_id": sid, "message": "x" * 5000})).status_code == 400
    assert (await http.post(AGENT + "/agent/api/chat", json={"session_id": "nope", "message": "x"})).status_code == 404


@pytest.mark.parametrize("args", ['{"order_id": "ORDER", "item_ids": [99999999999], "reason": "cold"}', '{"order_id": "ORDER", "item_ids": [1e999], "reason": "cold"}',
                                  '{"order_id": "ORDER\\u0000", "item_ids": [1], "reason": "cold"}', '[1]', '{"order_id": "ORDER", "item_ids": 5}'])
async def test_a_bad_tool_argument_never_locks_the_chat(http, shop, args):
    sid, o = shop
    call = {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "issue_refund", "arguments": args.replace("ORDER", o["cold"].id)}}]}
    await mock(rules=[{"match": "it was cold", "reply": call}, {"match": '"tool"', "reply": "Which item was it?"}])
    await chat(http, sid, "it was cold")
    await mock()
    assert (await chat(http, sid, "hello again"))["reply"] and not await refunds(o["cold"].id)
