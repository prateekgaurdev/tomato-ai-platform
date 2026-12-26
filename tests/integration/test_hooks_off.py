"""With EVAL_HOOKS off, the test hooks must not exist and the chaos header must do nothing."""
import httpx
import pytest

from tests.conftest import P, _uvicorn, _wait, ask, new_team


@pytest.fixture
async def closed(stack, monkeypatch):
    from tests import conftest
    monkeypatch.setitem(conftest.ENV, "EVAL_HOOKS", "false")
    procs = {n: _uvicorn(t, P["agent"] + i, f"closed-{n}") for i, (n, t) in enumerate((("gw", "tomato.gateway.app:app"), ("ctl", "tomato.control.app:app")), 5)}
    urls = {n: f"http://127.0.0.1:{P['agent'] + i}" for i, n in enumerate(procs, 5)}
    try:
        for n in procs:
            await _wait(urls[n], procs[n], f"closed-{n}")
        yield urls
    finally:
        for p in procs.values():
            p.terminate()


async def test_hooks_disappear_and_chaos_is_ignored(http, closed):
    assert (await http.post(closed["ctl"] + "/api/eval/team", json={})).status_code == 404
    assert (await http.get(closed["ctl"] + "/api/eval/providers")).status_code == 404
    r = await ask(http, await new_team(), url=closed["gw"], headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "groq" and r.headers["x-tomato-attempts"] == "1"
