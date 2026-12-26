"""Tests run the real services as separate processes against real Postgres and Redis.

"groq" and "gemini" point at the mock provider, so the real adapters run without spending quota.
"""
import asyncio
import os
import pathlib
import subprocess
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
SLOT = int(os.environ.get("TEST_SLOT", "0"))          # scripts/test.sh runs several stacks side by side
P = {n: 19000 + SLOT * 20 + i for i, n in enumerate(("gw", "gw2", "ctl", "agent", "mock", "spare"))}
DB = f"tomato_test_{SLOT}"
ENV = {
    "DATABASE_URL": f"postgresql://tomato:test@127.0.0.1:55432/{DB}",
    "DATABASE_URL_RO": f"postgresql://tomato_ro:ro-test@127.0.0.1:55432/{DB}",
    "READONLY_DB_PASSWORD": "ro-test",
    "REDIS_URL": f"redis://127.0.0.1:56379/{SLOT}",
    "GROQ_API_KEY": "test-groq-secret", "GEMINI_API_KEY": "test-gemini-secret",
    "GROQ_BASE_URL": f"http://127.0.0.1:{P['mock']}/groq",
    "GEMINI_BASE_URL": f"http://127.0.0.1:{P['mock']}/gemini",
    "MOCK_BASE_URL": f"http://127.0.0.1:{P['mock']}/mock",
    "GATEWAY_URL": f"http://127.0.0.1:{P['gw']}", "AGENT_URL": f"http://127.0.0.1:{P['agent']}",
    "PUBLIC_URL": f"http://127.0.0.1:{P['ctl']}",
    "EVAL_HOOKS": "true", "USD_INR": "90", "INTERNAL_KEY": "test-internal", "AGENT_GATEWAY_KEY": "tmk_test-agent-key",
    "SESSION_SECRET": "test-session", "ADMIN_PASSWORD": "admin-pw", "JUDGE_PASSWORD": "judge-pw", "MCP_TOKEN": "mcp-test",
    "GROQ_DAILY_CALLS": "1000000", "GEMINI_DAILY_CALLS": "1000000", "PLATFORM_DAILY_CAP_INR": "100000",
    "PUBLIC_LIMITS": "off", "CLAIM_IDLE_MS": "1500", "EMBED_WARM": "off", "EMBED_MAX_WAIT_S": "5",
    "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT),
}
os.environ.update(ENV)

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from tomato.common import db  # noqa: E402
from tomato.common.redis import client as redis_client  # noqa: E402

GW, GW2, CTL, AGENT, MOCK = (f"http://127.0.0.1:{P[k]}" for k in ("gw", "gw2", "ctl", "agent", "mock"))
LOGS = ROOT / "test-results" / str(SLOT)


def _spawn(args: list[str], name: str) -> subprocess.Popen:
    LOGS.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([sys.executable, *args], cwd=ROOT, env={**os.environ, **ENV},
                            stdout=open(LOGS / f"{name}.log", "w"), stderr=subprocess.STDOUT)


def _uvicorn(app: str, port: int, name: str) -> subprocess.Popen:
    return _spawn(["-m", "uvicorn", app, "--port", str(port), "--log-level", "info"], name)


async def _wait(url: str, proc: subprocess.Popen, name: str) -> None:
    async with httpx.AsyncClient() as c:
        for _ in range(240):
            if proc.poll() is not None:
                break
            try:
                if (await c.get(url + "/healthz", timeout=1)).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.25)
    raise RuntimeError(f"{name} did not start:\n" + (LOGS / f"{name}.log").read_text(encoding="utf8", errors="replace")[-3000:])


@pytest.fixture(scope="session")
async def stack():
    admin = await asyncpg.connect("postgresql://tomato:test@127.0.0.1:55432/tomato_test")
    if not await admin.fetchval("select 1 from pg_database where datname=$1", DB):
        await admin.execute(f"create database {DB}")
    await admin.close()
    p = await db.pool()
    await p.execute("drop schema public cascade; create schema public; drop schema if exists shop cascade")
    await redis_client().flushdb()
    await db.close()
    seed = _spawn(["-m", "scripts.seed"], "seed")            # before any service, so a failure here leaves nothing running
    while seed.poll() is None:
        await asyncio.sleep(0.1)
    assert seed.returncode == 0, (LOGS / "seed.log").read_text(encoding="utf8", errors="replace")[-3000:]
    procs = {"mock": _uvicorn("tomato.mockllm.app:app", P["mock"], "mock")}
    services = {"gw": "tomato.gateway.app:app", "gw2": "tomato.gateway.app:app",
                "ctl": "tomato.control.app:app", "agent": "tomato.agent.app:app"}
    for name, target in services.items():
        if (ROOT / (target.split(":")[0].replace(".", "/") + ".py")).exists():
            procs[name] = _uvicorn(target, P[name], name)
    for name, mod in {"worker": "tomato.worker.main", "evals": "tomato.evals.runner"}.items():
        if (ROOT / (mod.replace(".", "/") + ".py")).exists():
            procs[name] = _spawn(["-m", mod], name)
    try:
        await asyncio.gather(*[_wait(f"http://127.0.0.1:{P[n]}", procs[n], n) for n in procs if n in P])
        yield procs
    finally:
        for pr in procs.values():
            pr.terminate()
        await db.close()


@pytest.fixture
async def http(stack):
    async with httpx.AsyncClient(timeout=70) as c:
        yield c


@pytest.fixture(autouse=True)
async def clean(request):
    """Fresh provider behaviour and fresh breakers for every test that uses the running stack."""
    if "stack" in request.fixturenames:
        await mock()
        r = redis_client()
        for pat in ("brk:*", "cool:*", "lat:*", "cap:*"):
            keys = [k async for k in r.scan_iter(pat, count=1000)]
            if keys:
                await r.delete(*keys)
    yield


async def mock(modes: dict | None = None, rules: list | None = None) -> None:
    async with httpx.AsyncClient() as c:
        await c.post(MOCK + "/control", json={"modes": modes or {}, "rules": rules or []})


async def received(provider: str | None = None) -> list[dict]:
    async with httpx.AsyncClient() as c:
        rows = (await c.get(MOCK + "/received")).json()
    return [r for r in rows if provider in (None, r["provider"])]


def bearer(key: str, **extra) -> dict:
    return {"Authorization": f"Bearer {key}", **extra}


async def new_team(**kw) -> str:
    from tomato.common.config_store import create_team
    kw.setdefault("rpm", 10_000)
    kw.setdefault("cache_enabled", False)
    return await create_team(kw.pop("name", "t-" + uuid.uuid4().hex[:8]), allow_mock=kw.pop("allow_mock", True), **kw)


async def ask(http, key, text="hi", model="auto", url=None, headers=None, **body):
    return await http.post((url or GW) + "/v1/chat/completions", headers=bearer(key, **(headers or {})),
                           json={"model": model, "messages": [{"role": "user", "content": text}], **body})


async def eventually(fn, timeout=10.0):
    """Wait for async work (the trace pipeline) to land."""
    end = time.monotonic() + timeout
    while True:
        v = await fn()
        if v or time.monotonic() > end:
            return v
        await asyncio.sleep(0.1)


@pytest.fixture
async def key(stack):
    return await new_team()
