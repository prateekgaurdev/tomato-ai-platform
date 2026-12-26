"""The two test hooks from the brief. Active only when EVAL_HOOKS=true."""
import os
import uuid

from fastapi import APIRouter, Request

from ..common import settings
from ..common.config_store import create_team
from ..common.errors import ApiError
from ..common.money import MICRO
from ..common.text import read_json
from ..gateway.providers import REAL
from .ratelimit import per_ip

router = APIRouter(prefix="/api/eval")


def _enabled() -> None:
    if not settings.EVAL_HOOKS:
        raise ApiError(404, "not_found", "Not found.")


def _number(body: dict, name: str, default, low, high):
    v = body.get(name)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < low:
        raise ApiError(400, "invalid_request", f"'{name}' must be a number of at least {low}.", param=name)
    return min(v, high)


@router.post("/team")
async def make_team(request: Request):
    _enabled()
    await per_ip(request, "eval-team", 30, 60)
    raw = await request.body()
    try:
        body = read_json(raw) if raw.strip() else {}
    except ValueError:
        raise ApiError(400, "invalid_request", "The request body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "The request body must be a JSON object.")
    topics = body.get("blocked_topics") or []
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise ApiError(400, "invalid_request", "'blocked_topics' must be a list of text.", param="blocked_topics")
    budget = _number(body, "budget_inr", 20, 0, float(os.environ.get("EVAL_MAX_BUDGET_INR", "50")))
    key = await create_team("eval-" + uuid.uuid4().hex[:6], kind="eval", rpm=int(_number(body, "rpm", 60, 1, 600)),
                            budget_micro=round(budget * MICRO), blocked_topics=[t.strip()[:80] for t in topics if t.strip()][:20],
                            expires_days=7)
    return {"api_key": key}


@router.get("/providers")
async def providers():
    _enabled()
    return {"providers": REAL}
