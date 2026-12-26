"""The promotion gate: a prompt version goes live only if a finished run shows it is not worse."""
from ..common import db
from ..common.errors import ApiError
from ..gateway.prompts import publish_prompt
from .scoring import summarise


async def can_promote(prompt_id, version: int) -> tuple[bool, str]:
    p = await db.pool()
    v = await p.fetchrow("""select v.was_live, p.live_version from prompts p join prompt_versions v on v.prompt_id = p.id
                            where p.id = $1 and v.version = $2""", prompt_id, version)
    if v is None:
        return False, f"Version {version} does not exist."
    if v["live_version"] == version:
        return False, f"Version {version} is already live."
    if v["was_live"]:
        return True, "This version was live before, so going back to it is always allowed."
    need = [version] + ([v["live_version"]] if v["live_version"] else [])
    run = await p.fetchrow("""select id from eval_runs where prompt_id = $1 and status = 'done' and versions @> $2::int[]
                              order by finished_at desc limit 1""", prompt_id, need)
    if run is None:
        return False, "Run an eval that includes " + (f"both version {version} and the live version {v['live_version']}."
                                                      if v["live_version"] else f"version {version} first.")
    rows = summarise([dict(r) for r in await p.fetch("select * from eval_results where run_id = $1", run["id"])])
    new = {r["model"]: r for r in rows if r["version"] == version}
    if not v["live_version"]:
        return True, f"First version: scored {_avg(new):.0%} in a finished run."
    old = {r["model"]: r for r in rows if r["version"] == v["live_version"]}
    score = f"version {version} scored {_avg(new):.0%}, live version {v['live_version']} scored {_avg(old):.0%}"
    if _avg(new) < _avg(old):
        return False, f"Refused: {score}."
    worse = [f"{m} got {old[m]['correct'] - new[m]['correct']} more items wrong" for m in new if m in old and new[m]["correct"] < old[m]["correct"] - 1]
    if worse:
        return False, f"Refused: {score}, but it is worse on one model ({'; '.join(worse)})."
    return True, f"Passed: {score}."


def _avg(by_model: dict) -> float:
    return sum(r["accuracy"] for r in by_model.values()) / len(by_model) if by_model else 0.0


async def promote(prompt_id, version: int, actor: str, override_reason: str | None = None) -> str:
    """Move the live pointer. The gateway follows on its next request."""
    ok, why = await can_promote(prompt_id, version)
    reason = (override_reason or "").strip()
    if not ok and (not reason or "does not exist" in why or "already live" in why):
        raise ApiError(409, "gate_refused", why)
    p = await db.pool()
    async with p.acquire() as c, c.transaction():
        row = await c.fetchrow("update prompts set live_version = $2 where id = $1 returning team_id::text, name", prompt_id, version)
        await c.execute("update prompt_versions set was_live = true where prompt_id = $1 and version = $2", prompt_id, version)
        await c.execute("insert into audit_log (actor, action, target, detail) values ($1, 'promote', $2, $3)", actor, str(prompt_id),
                        {"prompt": row["name"], "version": version, "gate": why, "override_reason": reason if not ok else None})
    await publish_prompt(row["team_id"], row["name"])
    return why if ok else f"Overridden: {reason}"
