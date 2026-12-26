import json

import pytest

from tests.conftest import CTL, eventually, mock
from tomato.common import db


async def run(http, name, **body):
    r = await http.post(f"{CTL}/api/lab/{name}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def refund_script():
    return [{"match": "Where is my refund", "reply": {"tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "issue_refund", "arguments": '{"order_id": "ORDER", "item_ids": [1], "reason": "cold"}'}}]}}, {"match": '"status', "reply": "₹160 is refunded.", "times": 9}]


async def test_budget_race_counts_real_answers(http):
    d = await run(http, "budget-race")
    n = d["numbers"]
    assert d["passed"] and n["sent"] == 30 and n["answered"] + n["refused"] == 30 and 1 <= n["answered"] < 30
    assert n["spent_micro"] <= n["budget_micro"] and d["simulated"]


async def test_near_miss_shows_a_hit_and_a_refusal(http):
    await mock(rules=[{"match": "single answer", "reply": '{"same": true}', "times": 9}])
    d = await run(http, "near-miss")
    assert d["passed"] and [s["cache"] for s in d["steps"]] == ["miss", "hit", "miss"] and len(d["trace_ids"]) == 3


async def test_near_miss_does_not_pass_when_the_cache_is_wrong(http):
    d = await run(http, "near-miss", question="What is a thali?", reworded="Who won the 1983 cricket cup?", changed="What is a dosa?")
    assert not d["passed"]


@pytest.mark.parametrize("text", ["मेरा नंबर ९८७६५४३२१० है", "mera number nau aath saat chhe paanch chaar teen do ek shunya hai"])
async def test_hindi_pii_shows_what_was_really_stored(http, text):
    d = await run(http, "hindi-pii", text=text)
    assert d["passed"] and "[PHONE_1]" in d["stored"] and "९८७" not in json.dumps(d["stored"]) and d["numbers"]["found"] == {"PHONE": 1}


async def test_hindi_pii_does_not_pass_when_there_was_nothing_to_hide(http):
    assert not (await run(http, "hindi-pii", text="नमस्ते"))["passed"]


async def test_refund_failover_counts_the_ledger(http):
    await mock(rules=[{"match": "biryani", "reply": {"tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "get_order", "arguments": "{}"}}]}, "times": 0}])
    d = await run(http, "refund-failover")
    p = await db.pool()
    rows = await p.fetchval("select count(*) from shop.refunds where order_id=$1", d["order_id"])
    assert d["numbers"]["refunds"] == rows and d["passed"] is (rows == 1)


async def test_breaker_opens_waits_and_closes(http):
    d = await run(http, "breaker")
    assert d["passed"] and d["simulated"] and [s["state"] for s in d["steps"] if s.get("changed")] == ["open", "half_open", "closed"]


async def test_unknown_and_oversized_input(http):
    assert (await http.post(CTL + "/api/lab/nope", json={})).status_code == 404
    assert (await http.post(CTL + "/api/lab/hindi-pii", json={"text": "x" * 5000})).status_code == 400
