"""Everything that happens after the customer has their answer: save traces, write the bill, tidy up."""
import asyncio
import datetime as dt
import json
import logging
import os
import socket

import asyncpg

from ..common import db
from ..common.redis import REDIS_DOWN, client
from ..common.text import scrub
from ..gateway import budget
from . import daily, shadow

log = logging.getLogger("tomato.worker")
GROUP, NAME = "writers", f"{socket.gethostname()}-{os.getpid()}"
CLAIM_IDLE_MS, MAX_TRIES, BATCH = int(os.environ.get("CLAIM_IDLE_MS", "30000")), 5, 200
DB_DOWN = (OSError, asyncio.TimeoutError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.CannotConnectNowError)

TRACE_COLS = ("trace_id ts team_id key_id route policy requested_model provider model status error_code stream attempts fallback "
              "prompt_tokens completion_tokens cost_micro ttft_ms latency_ms overhead_ms cache_status cache_reason redactions "
              "prompt_name prompt_version experiment_id arm chaos schema_repaired simulated purpose parent_id input output").split()
CHARGE_COLS = ("charge_id trace_id team_id ts period_key provider model purpose prompt_tokens completion_tokens cost_micro source").split()


def _insert(table: str, cols: list[str], key: str) -> str:
    marks = ", ".join(f"${i + 1}" for i in range(len(cols)))
    return f"insert into {table} ({', '.join(cols)}) values ({marks}) on conflict ({key}) do nothing"


SQL = {"traces": (_insert("traces", TRACE_COLS, "trace_id"), TRACE_COLS),
       "charges": (_insert("usage_ledger", CHARGE_COLS, "charge_id"), CHARGE_COLS)}


def _row(event: dict, cols: list[str]) -> tuple:
    event = scrub(event)
    event["ts"] = dt.datetime.fromtimestamp(event["ts"], dt.UTC)
    return tuple(event.get(c) for c in cols)


async def write(stream: str, entries: list[tuple[str, dict]]) -> list[str]:
    """Save a batch and return the IDs that are safely stored. Repeats do nothing, because inserts are keyed."""
    sql, cols = SQL[stream]
    p, rows = await db.pool(), []
    for eid, f in entries:
        try:
            rows.append((eid, _row(json.loads(f["d"]), cols)))
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("unreadable event %s in %s", eid, stream)
    try:
        if rows:
            await p.executemany(sql, [r for _, r in rows])
        return [eid for eid, _ in rows]
    except DB_DOWN:
        raise
    except Exception:                                      # one bad row fails the batch: save the others singly
        saved = []
        for eid, r in rows:
            try:
                await p.execute(sql, *r)
                saved.append(eid)
            except DB_DOWN:
                raise
            except Exception as e:
                log.warning("cannot store %s from %s: %s", eid, stream, type(e).__name__)
        return saved


async def _bury(stream: str) -> None:
    """After 5 tries an event moves to the dead-letter stream, where the dashboard counts it."""
    r = client()
    for p in await r.xpending_range(stream, GROUP, "-", "+", 100, idle=CLAIM_IDLE_MS):
        if p["times_delivered"] >= MAX_TRIES:
            for _id, f in await r.xrange(stream, p["message_id"], p["message_id"]):
                await r.xadd("dead", {"stream": stream, **f}, maxlen=10_000, approximate=True)
            await r.xack(stream, GROUP, p["message_id"])
            await r.xdel(stream, p["message_id"])


async def consume(stream: str, handle=None, batch: int = BATCH) -> None:
    r = client()
    ready = False
    while True:
        try:
            if not ready:
                try:
                    await r.xgroup_create(stream, GROUP, id="0", mkstream=True)
                except Exception as e:
                    if "BUSYGROUP" not in str(e):
                        raise
                ready = True
            await _bury(stream)
            claimed = (await r.xautoclaim(stream, GROUP, NAME, CLAIM_IDLE_MS, "0-0", count=batch))[1]
            fresh = await r.xreadgroup(GROUP, NAME, {stream: ">"}, count=batch, block=None if claimed else 300)
            entries = [e for e in claimed if e[1]] + (fresh[0][1] if fresh else [])
            while entries:
                try:
                    done = await (handle(entries) if handle else write(stream, entries))
                    break
                except DB_DOWN:                            # Postgres is away: wait, nothing is lost or counted as a failure
                    await asyncio.sleep(2)
            if entries and done:
                await r.xack(stream, GROUP, *done)
                await r.xdel(stream, *done)
        except REDIS_DOWN:
            ready = False
            await asyncio.sleep(1)
        except Exception:
            log.exception("consumer %s", stream)
            ready = False                                  # Redis may have been wiped, which loses the group
            await asyncio.sleep(1)


async def every(seconds: float, job, *args) -> None:
    while True:
        try:
            await job(*args)
        except Exception:
            log.exception("job %s", job.__name__)
        await asyncio.sleep(seconds)


async def tidy() -> None:
    """Delete what has expired: test teams, visitor shops and chats, cached answers and old traces. The bill is kept."""
    p = await db.pool()
    await p.execute("delete from cache_entries where expires_at < now()")
    await p.execute("delete from teams where expires_at < now()")
    await p.execute("delete from shop.customers where expires_at < now()")
    await p.execute("delete from shop.agent_steps where created_at < now() - interval '7 days'")
    await p.execute("delete from traces where ts < now() - interval '45 days' or (status = 429 and ts < now() - interval '2 days')")
    await p.execute("delete from shadow_results where created_at < now() - interval '45 days'")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    await asyncio.gather(consume("traces"), consume("charges"), consume("shadow", shadow.handle, 4), every(5, budget.sweep_stale),
                         every(600, tidy), every(1800, daily.run) if os.environ.get("DAILY_CHECK") == "on" else asyncio.sleep(0))


if __name__ == "__main__":
    asyncio.run(main())
