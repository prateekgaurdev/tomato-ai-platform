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
