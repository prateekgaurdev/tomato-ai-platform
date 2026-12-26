"""Live numbers for the public home page. Cached for 10 seconds, so a crowd costs one query."""
import json

from fastapi import APIRouter

from ..common.redis import client
from . import metrics

router = APIRouter()


@router.get("/api/status")
async def status():
    if hit := await client().get("public:status"):
        return json.loads(hit)
    w = metrics.window("24h")
    t, c = await metrics.totals(w), await metrics.cache_stats(w)
    out = {"providers": [{k: p[k] for k in ("name", "breaker", "retry_in_s", "p50_ms")} for p in await metrics.provider_health()],
           "last_24h": {**{k: t[k] for k in ("requests", "errors", "p50_ms", "p95_ms", "fallbacks", "redacted", "spend_micro")},
                        "overhead_p50_ms": round(t["overhead_p50_ms"], 1), "cache_hit_rate": c["hit_rate"]}}
    await client().set("public:status", json.dumps(out), ex=10)
    return out
