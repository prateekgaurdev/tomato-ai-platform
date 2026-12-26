import pytest

from tests.conftest import CTL, GW, ask, bearer
from tomato.common.errors import ApiError


async def test_eval_team_returns_only_api_key_and_it_works(http):
    r = await http.post(CTL + "/api/eval/team", json={"rpm": 5})
    assert r.status_code == 200 and set(r.json()) == {"api_key"}
    assert (await ask(http, r.json()["api_key"])).status_code == 200


async def test_eval_team_accepts_an_empty_body(http):
    assert set((await http.post(CTL + "/api/eval/team")).json()) == {"api_key"}


async def test_providers_hides_the_mock(http):
    assert (await http.get(CTL + "/api/eval/providers")).json() == {"providers": ["groq", "gemini"]}


async def test_completion_round_trip(http, key):
    r = await ask(http, key, model="mock-fast")
    d = r.json()
    assert d["object"] == "chat.completion" and d["choices"][0]["message"]["content"]
    assert d["usage"]["total_tokens"] == d["usage"]["prompt_tokens"] + d["usage"]["completion_tokens"] > 0
    assert r.headers["x-tomato-trace-id"] and r.headers["x-tomato-provider"] == "mock"


@pytest.mark.parametrize("raw", [b"{not json", b'{"model":"auto","messages":[]}', b'{"model":"auto"}', b"[]",
                                 b'{"model":"auto","messages":["hi"]}', b'{"model":"auto","messages":[{"content":"x"}]}',
                                 b'{"model":"auto","max_tokens":-4,"messages":[{"role":"user","content":"x"}]}'])
async def test_bad_body_is_400(http, key, raw):
    r = await http.post(GW + "/v1/chat/completions", headers=bearer(key), content=raw)
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"


async def test_missing_and_wrong_key_are_401(http):
    for h in ({}, bearer("tmk_wrong"), {"Authorization": "Basic x"}):
        r = await http.post(GW + "/v1/chat/completions", headers=h, json={"model": "auto", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


async def test_a_team_without_permission_cannot_use_the_simulated_provider(http):
    from tests.conftest import new_team
    r = await ask(http, await new_team(allow_mock=False), model="mock-fast")
    assert r.status_code == 200 and r.headers["x-tomato-provider"] in ("groq", "gemini")


async def test_models_endpoint_lists_real_models(http, key):
    ids = [m["id"] for m in (await http.get(GW + "/v1/models", headers=bearer(key))).json()["data"]]
    assert "openai/gpt-oss-20b" in ids and "auto" in ids


@pytest.mark.parametrize("path", ["/", "/lab", "/admin", "/healthz"])
async def test_uptime_checkers_may_use_head(http, path):
    assert (await http.head(CTL + path)).status_code == 200


async def test_each_refused_key_gets_its_own_error():
    """Raising one shared exception again and again keeps every request's memory alive."""
    from starlette.requests import Request

    from tomato.gateway.pipeline import authenticate
    seen = []
    for _ in range(2):
        with pytest.raises(ApiError) as e:
            await authenticate(Request({"type": "http", "headers": []}))
        seen.append(e.value)
    assert seen[0] is not seen[1] and seen[0].status == 401


async def raw(http, key, body: str, url=None):
    return await http.post((url or GW) + "/v1/chat/completions", headers=bearer(key), content=body.encode())


@pytest.mark.parametrize("body", [
    '{"messages": [{"role": "user", "content": [{"type": "text", "text": null}]}]}',
    '{"messages": [{"role": "user", "content": "x"}], "temperature": NaN}',
    '{"messages": [{"role": "user", "content": "x"}], "temperature": 1e999}',
    '{"messages": [{"role": "user", "content": "x"}], "metadata": ' + "[" * 5000 + "]" * 5000 + "}",
    '{"messages": [{"role": "user", "content": "x"}], "metadata": ' + "[" * 700 + "]" * 700 + "}",
])
async def test_strange_bodies_get_a_clear_400(http, body):
    from tests.conftest import new_team
    r = await raw(http, await new_team(cache_enabled=True), body)
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error", r.text[:200]


@pytest.mark.parametrize("body", ['{"budget_inr": NaN}', "[" * 5000 + "]" * 5000, '{"rpm": 1e999}'])
async def test_strange_eval_team_bodies_get_a_clear_400(http, body):
    r = await http.post(CTL + "/api/eval/team", content=body.encode())
    assert r.status_code == 400 and r.json()["error"]["message"]


async def test_a_topic_with_an_invisible_zero_byte_is_accepted(http):
    r = await http.post(CTL + "/api/eval/team", json={"blocked_topics": ["poli\u0000tics"]})
    assert r.status_code == 200


async def test_a_bug_still_answers_in_the_openai_shape(monkeypatch):
    from starlette.requests import Request

    from tomato.gateway import pipeline

    async def broken(_):
        raise RuntimeError("9812345670")
    monkeypatch.setattr(pipeline, "authenticate", broken)
    r = await pipeline.chat(Request({"type": "http", "headers": []}))
    assert r.status_code == 500 and b"internal_error" in r.body and b"98123" not in r.body


async def test_an_unknown_path_answers_in_the_openai_shape(http):
    r = await http.get(GW + "/v1/nothing-here")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


async def test_a_key_works_with_no_cache_when_postgres_is_away(monkeypatch, key):
    from tomato.common import db
    from tomato.common.config_store import team_by_key
    from tomato.gateway import cache
    from tomato.gateway.context import Ctx

    async def away(*_):
        raise OSError("no database")

    async def vector(_):
        return [0.1] * 384
    team = await team_by_key(key)
    monkeypatch.setattr(db, "pool", away)
    monkeypatch.setattr(cache, "embed", vector)
    look = cache.Lookup(Ctx("tr_x", team, {"messages": [{"role": "user", "content": "How long is a refund?"}]}))
    assert await look.find() is None and look.ctx.cache_reason == "store unavailable"
    await look.save({"model": "m", "choices": [{"finish_reason": "stop", "message": {"content": "2 days"}}]})
