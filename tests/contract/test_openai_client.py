"""The official OpenAI Python client must work against us unchanged."""
import asyncio
import json

import httpx
import openai
import pytest

from tests.conftest import GW, ask, bearer, eventually, mock, new_team, received
from tomato.common.config_store import team_by_key
from tomato.gateway import budget

TOOLS = [{"type": "function", "function": {"name": "get_order", "description": "d",
          "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}]
CALL = {"tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "get_order", "arguments": '{"order_id": "TOM-1001"}'}}]}
MSG = [{"role": "user", "content": "where is TOM-1001"}]


@pytest.fixture
async def oa(key):
    async with openai.AsyncOpenAI(api_key=key, base_url=GW + "/v1", max_retries=0) as c:
        yield c


async def test_plain_and_streamed_text(oa):
    r = await oa.chat.completions.create(model="auto", messages=MSG)
    chunks = [c async for c in await oa.chat.completions.create(model="auto", messages=MSG, stream=True)]
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == r.choices[0].message.content and chunks[-1].choices[0].finish_reason == "stop"
    assert len({c.id for c in chunks}) == 1 and all(c.usage is None for c in chunks)


async def test_usage_chunk_only_when_asked(oa):
    chunks = [c async for c in await oa.chat.completions.create(model="auto", messages=MSG, stream=True,
                                                               stream_options={"include_usage": True})]
    assert chunks[-1].usage.total_tokens > 0 and chunks[-1].choices == []


@pytest.mark.parametrize("model", ["openai/gpt-oss-20b", "gemini-3.5-flash-lite"])
async def test_tool_round_trip_streamed_and_not(oa, model):
    await mock(rules=[{"match": "TOM-1001", "reply": CALL, "times": 2}])
    r = await oa.chat.completions.create(model=model, messages=MSG, tools=TOOLS)
    tc = r.choices[0].message.tool_calls[0]
    assert r.choices[0].finish_reason == "tool_calls" and json.loads(tc.function.arguments) == {"order_id": "TOM-1001"}
    args = name = ""
    async for c in await oa.chat.completions.create(model=model, messages=MSG, tools=TOOLS, stream=True):
        for t in (c.choices[0].delta.tool_calls or []) if c.choices else []:
            name += t.function.name or ""
            args += t.function.arguments or ""
    assert name == "get_order" and json.loads(args) == {"order_id": "TOM-1001"}
    back = MSG + [r.choices[0].message.model_dump(exclude_none=True), {"role": "tool", "tool_call_id": tc.id, "content": "delivered"}]
    assert (await oa.chat.completions.create(model=model, messages=back, tools=TOOLS)).choices[0].message.content


async def test_a_failure_before_the_first_token_is_invisible(oa):
    await mock({"groq": "down"})
    chunks = [c async for c in await oa.chat.completions.create(model="openai/gpt-oss-20b", messages=MSG, stream=True)]
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)


async def test_a_cut_stream_is_reported_and_never_marked_done(http, key):
    r = await ask(http, key, model="mock-cut", stream=True)
    assert r.status_code == 200 and "upstream_stream_interrupted" in r.text and "[DONE]" not in r.text


async def test_errors_raise_the_right_client_exceptions(stack):
    bad = openai.AsyncOpenAI(api_key="tmk_bad", base_url=GW + "/v1", max_retries=0)
    with pytest.raises(openai.AuthenticationError):
        await bad.chat.completions.create(model="auto", messages=MSG)
    broke = openai.AsyncOpenAI(api_key=await new_team(budget_micro=0), base_url=GW + "/v1", max_retries=0)
    with pytest.raises(openai.RateLimitError):
        await broke.chat.completions.create(model="auto", messages=MSG)


async def test_a_client_that_leaves_early_is_still_charged_real_usage(key):
    async with httpx.AsyncClient(timeout=20) as c:
        async with c.stream("POST", GW + "/v1/chat/completions", headers=bearer(key),
                            json={"model": "mock-slow", "stream": True, "messages": MSG}) as r:
            async for _ in r.aiter_lines():
                break
    team = await team_by_key(key)

    async def settled():
        u = await budget.usage(team)
        return u["spent"] > 0 and u["reserved"] == 0 and u
    u = await eventually(settled, 8)
    assert u and u["tokens"] < 200                                       # the real count, not the 1,024 reserved


async def test_small_max_tokens_leaves_room_for_reasoning(http, key):
    await ask(http, key, model="openai/gpt-oss-20b", max_tokens=10)
    b = (await received("groq"))[-1]["body"]
    assert (b.get("max_completion_tokens") or b.get("max_tokens")) >= 300
