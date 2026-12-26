"""The five questions the platform can answer about itself. The MCP server and the "Ask" box share them."""
from typing import Any

from ..common.money import rupees
from . import metrics

PERIODS = "1h, 24h, today, yesterday, 7d or 30d. Days are calendar days in India."
OPEN_TEXT = ("demo", "lab")                        # only these teams' message text may be shown


async def top_spenders(period: str = "yesterday", limit: int = 5) -> list[dict[str, Any]]:
    """Which teams spent the most on LLM calls in a period, highest first."""
    r = await metrics.spend_by_team(metrics.window(period))
    return [{"team": x["team"], "spend_inr": round(rupees(x["spend_micro"]), 4), "requests": x["requests"], "tokens": x["tokens"]}
            for x in r[:max(1, min(limit, 50))]]


async def team_usage(team: str, period: str = "today") -> dict[str, Any]:
    """One team's spend, tokens, requests, models and budget in a period. `team` is its name or ID."""
    u = await metrics.team_usage(team, metrics.window(period))
    if u is None:
        raise ValueError(f"There is no team called '{team}'.")
    return {"team": u["name"], "spend_inr": round(rupees(u["spend_micro"]), 4), "tokens": u["tokens"], "requests": u["requests"],
            "budget_inr": rupees(u["budget_micro"]) if u["budget_micro"] is not None else None, "budget_period": u["period"], "rpm_limit": u["rpm"],
            "models": [{"model": m["model"], "spend_inr": round(rupees(m["spend_micro"]), 4), "calls": m["calls"]} for m in u["models"]]}


async def provider_health() -> list[dict[str, Any]]:
    """Each LLM provider right now: circuit breaker state, and its calls and failures in the last hour."""
    return [{k: p[k] for k in ("name", "breaker", "calls_1h", "failures_1h", "p50_ms", "calls_today", "daily_cap")} for p in await metrics.provider_health()]


async def recent_errors(period: str = "24h", limit: int = 10) -> list[dict[str, Any]]:
    """The latest failed or refused requests, with the reason and the providers that were tried."""
    return await metrics.recent_errors(metrics.window(period), max(1, min(limit, 50)))


async def get_trace(trace_id: str) -> dict[str, Any]:
    """Everything about one request: attempts, tokens, cost, timing, cache and guardrail results."""
    t = await metrics.trace(trace_id)
    if t is None:
        raise ValueError(f"There is no trace '{trace_id}'.")
    keep = ("trace_id ts team route policy provider model status error_code attempts fallback prompt_tokens completion_tokens cost_micro ttft_ms latency_ms "
            "overhead_ms cache_status cache_reason redactions prompt_name prompt_version arm chaos schema_repaired simulated").split()
    out = {k: t[k] for k in keep}
    return {**out, "input": t["input"], "output": t["output"]} if t["kind"] in OPEN_TEXT else out


TOOLS = [top_spenders, team_usage, provider_health, recent_errors, get_trace]
_S, _I = {"type": "string"}, {"type": "integer"}
_P = {"type": "string", "enum": ["1h", "24h", "today", "yesterday", "7d", "30d"]}
PARAMS = {"top_spenders": {"period": _P, "limit": _I}, "team_usage": {"team": _S, "period": _P}, "provider_health": {},
          "recent_errors": {"period": _P, "limit": _I}, "get_trace": {"trace_id": _S}}
SPECS = [{"type": "function", "function": {"name": f.__name__, "description": f.__doc__, "parameters": {
    "type": "object", "properties": PARAMS[f.__name__], "required": [k for k in PARAMS[f.__name__] if k in ("team", "trace_id")]}}} for f in TOOLS]
