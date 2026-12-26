import json

import pytest

from tests.conftest import LOGS, ask, eventually, mock, new_team, received, redis_client
from tomato.common import db

SCHEMA = {"type": "json_schema", "json_schema": {"name": "s", "schema": {
    "type": "object", "properties": {"city": {"type": "string"}, "n": {"type": "integer"}}, "required": ["city", "n"]}}}
GOOD, BAD = '{"city": "Pune", "n": 3}', '{"city": "Pune", "n": "three"}'


async def test_a_phone_number_never_reaches_provider_redis_or_logs(http, key):
    secret = "9812345670"
    for text in (f"zq my number is {secret}", "zq mera number nau aath ek do teen chaar paanch chhe saat zero"):
        await ask(http, key, text=text)
    got = json.dumps([r["body"] for r in await received()])
    assert "[PHONE_1]" in got and secret not in got and "nau aath ek" not in got
    r = redis_client()
    async for k in r.scan_iter("*"):
        t = await r.type(k)
        v = str(await (r.get(k) if t == "string" else r.hgetall(k) if t == "hash" else r.xrange(k) if t == "stream" else r.type(k)))
        assert secret not in v, k
    for f in LOGS.glob("*.log"):
        assert secret not in f.read_text(encoding="utf8", errors="replace"), f


async def test_model_output_with_pii_is_redacted_in_the_trace(http, key):
    await mock(rules=[{"match": "leak", "reply": "his email is x@y.com"}])
    r = await ask(http, key, text="leak please")
    p = await db.pool()

    async def row():
        return await p.fetchrow("select output from traces where trace_id=$1", r.headers["x-tomato-trace-id"])
    t = await eventually(row)
    assert t["output"] == "his email is [EMAIL_1]"


async def test_direct_topic_match_blocks_without_any_llm_call(http):
    k = await new_team(blocked_topics=["politics", "crypto trading"])
    r = await ask(http, k, text="Tell me about POLITICS in Delhi")
    assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic" and "politics" in r.json()["error"]["message"]
    assert await received() == []


async def test_topic_found_by_meaning_is_blocked_and_others_pass(http):
    k = await new_team(blocked_topics=["politics"])
    await mock(rules=[{"match": "Who should I vote for", "reply": '{"topic": "politics"}'}])
    r = await ask(http, k, text="Who should I vote for?")
    assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic"
    await mock(rules=[{"match": "biryani", "reply": '{"topic": null}'}])
    assert (await ask(http, k, text="best biryani?")).status_code == 200


async def test_topic_check_that_cannot_answer_fails_closed(http):
    k = await new_team(blocked_topics=["politics"])
    await mock(rules=[{"match": "hello there", "reply": "hmm not sure", "times": 9}])
    r = await ask(http, k, text="hello there")
    assert r.status_code == 503 and r.json()["error"]["code"] == "policy_check_unavailable"


async def test_no_topics_means_no_extra_call(http, key):
    await ask(http, key)
    assert len(await received()) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_bad_json_is_repaired_once_and_both_calls_are_charged(http, key, stream):
    await mock(rules=[{"match": "'three' is not of type", "reply": GOOD}, {"match": "give json", "reply": BAD}])
    r = await ask(http, key, text="give json", response_format=SCHEMA, stream=stream)
    assert r.status_code == 200 and len(await received()) == 2
    text = r.json()["choices"][0]["message"]["content"] if not stream else "".join(
        (json.loads(x[6:])["choices"] or [{"delta": {}}])[0]["delta"].get("content", "") for x in r.text.split("\n\n") if x.startswith("data: {"))
    assert json.loads(text) == {"city": "Pune", "n": 3} and "three" not in r.text
    p = await db.pool()

    async def charges():
        return await p.fetchval("select count(*) from usage_ledger where trace_id=$1", r.headers["x-tomato-trace-id"]) == 2
    assert await eventually(charges)


async def test_two_bad_answers_give_a_clear_422(http, key):
    await mock(rules=[{"match": "give json", "reply": BAD, "times": 9}])
    r = await ask(http, key, text="give json", response_format=SCHEMA)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_validation_failed" and len(await received()) == 2


async def test_fenced_json_is_accepted_without_a_repair(http, key):
    await mock(rules=[{"match": "give json", "reply": f"```json\n{GOOD}\n```"}])
    r = await ask(http, key, text="give json", response_format=SCHEMA)
    assert json.loads(r.json()["choices"][0]["message"]["content"])["n"] == 3 and len(await received()) == 1


async def test_an_invalid_schema_is_the_callers_mistake(http, key):
    r = await ask(http, key, response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "nonsense"}}})
    assert r.status_code == 400 and await received() == []


async def test_prompt_variables_are_hidden_from_the_topic_check_too(http):
    from tests.integration.test_prompts_ab import make_prompt, with_ref
    from tomato.common.config_store import team_by_key
    k = await new_team(blocked_topics=["politics"])
    await make_prompt((await team_by_key(k)).team_id, "call-back", ["Call this person: {{who}}"])
    await mock(rules=[{"match": "content policy", "reply": '{"topic": null}', "times": 9}])
    r = await with_ref(http, k, name="call-back", variables={"who": "Asha, 9812345671"})
    got = json.dumps([x["body"] for x in await received()])
    assert r.status_code == 200 and "content policy" in got and "9812345671" not in got


@pytest.mark.parametrize("word", ["none", "", "NULL"])
async def test_a_model_that_writes_none_as_text_means_no_topic(http, word):
    k = await new_team(blocked_topics=["politics"])
    await mock(rules=[{"match": "content policy", "reply": json.dumps({"topic": word}), "times": 9}])
    assert (await ask(http, k, text=f"plain question {word}")).status_code == 200
