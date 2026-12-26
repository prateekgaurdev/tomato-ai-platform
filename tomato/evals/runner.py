"""Run prompt versions against models on a labelled dataset.

Every call goes through the gateway with the model pinned and fallback off, so a score belongs to the model it
names. Each result is saved as it arrives; a run that is killed carries on from the items it has not done.
"""
import asyncio
import logging
import time

import httpx

from ..common import db, settings
from .scoring import label_of

log = logging.getLogger("tomato.evals")
LEASE_S, PER_MODEL, MAX_TRIES = 60, 2, 8
QUOTA_GONE_S = 90           # a provider that asks for a longer wait has no quota left today


async def start_run(team_id: str, prompt_id, dataset_id, versions: list[int], models: list[str]):
    return await (await db.pool()).fetchval(
        "insert into eval_runs (team_id, prompt_id, dataset_id, versions, models) values ($1::uuid,$2,$3,$4,$5) returning id",
        team_id, prompt_id, dataset_id, versions, models)


async def _claim():
    """Take the oldest waiting run, or one whose runner died and let its lease run out."""
    return await (await db.pool()).fetchrow(
        """update eval_runs set status='running', lease_until = now() + make_interval(secs => $1) where id = (
             select id from eval_runs where status='queued' or (status='running' and lease_until < now())
             order by created_at limit 1 for update skip locked)
           returning *, (select name from prompts where id = prompt_id) prompt_name,
                     (select labels from datasets where id = dataset_id) labels""", float(LEASE_S))


async def _one(http: httpx.AsyncClient, run, version: int, model: str, item) -> None:
    text = error = trace_id = None
    ms = cost = tokens = 0
    for n in range(MAX_TRIES):
        t = time.perf_counter()
        try:
            r = await http.post(settings.GATEWAY_URL + "/v1/chat/completions", json={
                "model": model, "temperature": 0, "max_tokens": 200, "messages": [],
                "prompt_ref": {"name": run["prompt_name"], "version": version, "variables": item["variables"]}}, headers={
                "Authorization": f"Bearer {settings.INTERNAL_KEY}", "X-Tomato-On-Behalf": str(run["team_id"]),
                "X-Tomato-Pin": "1", "X-Tomato-Purpose": "eval"})
        except httpx.HTTPError as e:
            error = f"gateway unreachable ({type(e).__name__})"
            await asyncio.sleep(2)
            continue
        ms, trace_id = round((time.perf_counter() - t) * 1000), r.headers.get("x-tomato-trace-id")
        if r.status_code == 200:
            d = r.json()
            text, error = d["choices"][0]["message"].get("content") or "", None
            cost = round(float(r.headers.get("x-tomato-cost-inr", 0)) * 1_000_000)
            tokens = (d.get("usage") or {}).get("total_tokens", 0)
            break
        error = r.json().get("error", {}).get("message", f"HTTP {r.status_code}")
        if r.status_code != 503 and r.json().get("error", {}).get("code") != "rate_limit_exceeded":
            break                                             # a budget or request error will not fix itself
        wait = float(r.headers.get("retry-after", 5))
        if wait > QUOTA_GONE_S:
            error = f"This model's quota is used up. The provider takes calls again in {round(wait / 60)} minutes."
            break
        await asyncio.sleep(min(20, wait * (1 + n / 2)))      # busy provider: wait, do not fail the item
    await (await db.pool()).execute(
        """insert into eval_results (run_id, version, model, item_id, output, correct, latency_ms, cost_micro, tokens, trace_id, error)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) on conflict do nothing""", run["id"], version, model, item["id"], (text or "")[:2000],
        error is None and label_of(text, list(run["labels"])) == item["expected"], ms, cost, tokens, trace_id, error)


async def execute(run) -> None:
    p = await db.pool()
    items = await p.fetch("select id, variables, expected from dataset_items where dataset_id=$1 order by position", run["dataset_id"])
    done = {(r["version"], r["model"], r["item_id"]) for r in await p.fetch("select version, model, item_id from eval_results where run_id=$1", run["id"])}
    limits = {m: asyncio.Semaphore(PER_MODEL) for m in run["models"]}

    async def keep_lease() -> None:
        while True:
            await asyncio.sleep(LEASE_S / 4)
            await p.execute("update eval_runs set lease_until = now() + make_interval(secs => $2) where id=$1", run["id"], float(LEASE_S))

    async with httpx.AsyncClient(timeout=75) as http:
        async def job(v, m, it):
            async with limits[m]:
                await _one(http, run, v, m, it)
        lease = asyncio.create_task(keep_lease())
        try:
            await asyncio.gather(*[job(v, m, it) for it in items for v in run["versions"] for m in run["models"] if (v, m, it["id"]) not in done])
        finally:
            lease.cancel()
    await p.execute("update eval_runs set status='done', finished_at=now() where id=$1", run["id"])


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    while True:
        try:
            run = await _claim()
            if run is None:
                await asyncio.sleep(1)
                continue
            log.info("run %s: %s versions x %s models", run["id"], len(run["versions"]), len(run["models"]))
            try:
                await execute(run)
            except Exception as e:
                log.exception("run failed")
                await (await db.pool()).execute("update eval_runs set status='failed', error=$2, finished_at=now() where id=$1", run["id"], str(e)[:300])
        except Exception:
            log.exception("runner")
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
