"""The hot path, in order. Read this file first: every request goes through chat() top to bottom."""
import asyncio
import hmac
import json
import logging
import time
import traceback
import uuid

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from ..common import settings
from ..common.config_store import team_by_id, team_by_key
from ..common.errors import REDIS_ERROR, ApiError, internal_error, render
from ..common.redis import REDIS_DOWN
from ..common.text import read_json
from ..common.types import TeamConfig, Usage
from . import attempt, budget, cache, catalog, experiments, prompts, router, schema_repair, sse, topics, trace
from .context import Ctx
from .redact import RedactionState, redact_body, redact_text

MAX_BODY = 2_000_000
log = logging.getLogger("tomato.gateway")


def no_key() -> ApiError:
    return ApiError(401, "invalid_api_key", "Missing or invalid API key. Send it as 'Authorization: Bearer <key>'.")


async def authenticate(req: Request) -> tuple[TeamConfig, bool]:
    scheme, _, raw = req.headers.get("authorization", "").partition(" ")
    raw = raw.strip()
    if scheme.lower() != "bearer" or not raw:
        raise no_key()
    if settings.INTERNAL_KEY and hmac.compare_digest(raw.encode(), settings.INTERNAL_KEY.encode()):
        team = await team_by_id(req.headers.get("x-tomato-on-behalf", ""))
        internal = True
    else:
        team, internal = await team_by_key(raw), False
    if team is None or (team.expires_at and team.expires_at < time.time()):
        raise no_key()
    return team, internal


def parse(raw: bytes) -> dict:
    """Reject anything malformed here, so nothing later has to guess at types."""
    def bad(msg, param=None):
        return ApiError(400, "invalid_request", msg, param=param)
    if len(raw) > MAX_BODY:
        raise bad("The request body is larger than 2 MB.")
    try:
        body = read_json(raw)
    except ValueError:
        raise bad("The request body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise bad("The request body must be a JSON object.")
    msgs = body.setdefault("messages", [] if body.get("prompt_ref") else None)
    if not isinstance(msgs, list) or (not msgs and not body.get("prompt_ref")):
        raise bad("'messages' must be a non-empty list.", "messages")
    for i, m in enumerate(msgs):
        if not isinstance(m, dict) or m.get("role") not in ("system", "developer", "user", "assistant", "tool"):
            raise bad(f"messages[{i}] needs a valid 'role'.", f"messages[{i}].role")
        if not isinstance(m.get("content"), (str, list, type(None))):
            raise bad(f"messages[{i}].content must be text.", f"messages[{i}].content")
        for part in m["content"] if isinstance(m.get("content"), list) else ():
            if not isinstance(part, dict) or not isinstance(part.get("text", ""), str) or (part.get("type") == "text" and "text" not in part):
                raise bad(f"messages[{i}].content has a part that is not valid.", f"messages[{i}].content")
        if m.get("content") is None and not m.get("tool_calls"):
            raise bad(f"messages[{i}] has no content.", f"messages[{i}].content")
        if not isinstance(m.get("tool_calls") or [], list):
            raise bad(f"messages[{i}].tool_calls must be a list.", f"messages[{i}].tool_calls")
    for k in ("max_tokens", "max_completion_tokens"):
        v = body.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
            raise bad(f"'{k}' must be a positive whole number.", k)
    if body.get("n") not in (None, 1):
        raise bad("Only n=1 is supported.", "n")
    if not isinstance(body.get("model", "auto"), str):
        raise bad("'model' must be text.", "model")
    for k, t in (("tools", list), ("response_format", dict), ("stream_options", dict), ("prompt_ref", dict), ("user", str)):
        if body.get(k) is not None and not isinstance(body[k], t):
            raise bad(f"'{k}' has the wrong type.", k)
    return body


def chaos_from(req: Request) -> set[str]:
    if not settings.EVAL_HOOKS:
        return set()
    names = set()
    for part in req.headers.get("x-tomato-chaos", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == "fail-provider":
            names |= {x.strip().lower() for x in v.split(",") if x.strip()}
    return names


async def chat(req: Request) -> Response:
    ctx: Ctx | None = None
    try:
        t0 = time.perf_counter()
        team, internal = await authenticate(req)                                      # 1. who is calling
        body = parse(await req.body())
        ctx = Ctx("tr_" + uuid.uuid4().hex[:24], team, body, t0=t0, chaos=chaos_from(req), pool=team.pool,
                  requested_model=body.get("model") or "auto", stream=bool(body.get("stream")))
        if internal:
            ctx.purpose = req.headers.get("x-tomato-purpose", "answer")
            ctx.pinned = req.headers.get("x-tomato-pin") == "1"
            ctx.pool = "evals" if ctx.purpose in ("eval", "shadow") else "shared"
        return await handle(ctx, body)
    except ApiError as e:
        if ctx:
            trace.emit(ctx, e.status, e.code)
        return render(e, ctx.headers() if ctx else None)
    except REDIS_DOWN:
        return render(REDIS_ERROR)
    except Exception as e:                    # a bug of ours. The log gets the place, never the text, which may be personal
        at = traceback.extract_tb(e.__traceback__)[-1]
        log.error("%s at %s:%s, trace %s", type(e).__name__, at.filename, at.lineno, ctx.trace_id if ctx else "-")
        if ctx:
            trace.emit(ctx, 500, "internal_error")
        return render(internal_error(), ctx.headers() if ctx else None)


async def handle(ctx: Ctx, body: dict) -> Response:
    known = await catalog.model(ctx.requested_model)
    router.pick_route(ctx, known)
    if ctx.team.key_id != "internal":
        await budget.check_rpm(ctx.team)                                              # 2. requests per minute
    cheapest = min((m for m in await catalog.models() if m.provider != "mock"), key=lambda m: m.out_milli)
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or budget.LEAST_OUTPUT
    await budget.gate(ctx.team, cheapest, budget.estimate_prompt(body), min(asked, budget.LEAST_OUTPUT))   # 3. money left

    arm = {} if known else experiments.enrol(ctx, body.get("user"))
    body = await prompts.apply(ctx, body, arm.get("prompt_version"))                  # 4. stored prompt, A/B arm

    want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    body, found = await redact(body)                                                  # 5. hide personal data
    ctx.body, ctx.redacted, ctx.redactions = body, True, found
    ctx.prompt_values = redact_text(ctx.prompt_values, RedactionState())
    await topics.check(ctx)                                                           # 6. blocked topics

    ctx.cache_reason = cache.why_not(ctx) or ""                                       # 7. a safe earlier answer?
    look = None if ctx.cache_reason else cache.Lookup(ctx)
    if look and (stored := await look.find()):
        return reply(ctx, cache.as_new(ctx, stored), want_usage)

    body, schema = schema_repair.prepare(body)
    if ctx.stream and not schema:                                                     # 8-9. route and try providers
        opened = await attempt.run(ctx, body, stream=True)

        async def finish(col: sse.Collector, usage: Usage | None, err) -> None:
            await charge(ctx, opened, usage)
            if look and err is None:
                await look.save(clean(ctx, {"choices": [{"message": col.message(), "finish_reason": col.finish}], "usage": col.usage}))
            text = json.dumps(col.message(), ensure_ascii=False) if col.tools else "".join(col.text)
            trace.emit(ctx, 200 if err is None else 502, "upstream_stream_interrupted" if err else None, text)
            if err is None:
                trace.shadow(ctx, text)
        ctx.first_byte()
        return StreamingResponse(sse.pump(ctx, opened, want_usage, finish), media_type="text/event-stream",
                                 headers={**ctx.headers(), "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    response = await complete(ctx, body)
    if schema:                                                                        # 10. check, repair once
        response = await schema_repair.ensure_valid(ctx, body, schema, response, complete)
    if look:
        await look.save(response)
    return reply(ctx, response, want_usage)


def reply(ctx: Ctx, response: dict, want_usage: bool) -> Response:
    """11. Send a whole answer, as JSON or as a stream, and queue the trace."""
    ctx.first_byte()
    trace.emit(ctx, 200, output=text_of(response))
    trace.shadow(ctx, text_of(response))
    if ctx.stream:
        return StreamingResponse(sse.replay(ctx, response, want_usage), media_type="text/event-stream",
                                 headers={**ctx.headers(), "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return JSONResponse(response, headers=ctx.headers())


async def redact(body: dict) -> tuple[dict, dict]:
    big = sum(len(str(m.get("content") or "")) for m in body["messages"]) > 50_000
    out, state = await asyncio.to_thread(redact_body, body) if big else redact_body(body)
    return out, state.counts


async def complete(ctx: Ctx, body: dict) -> dict:
    """One whole answer from the best available provider, paid for."""
    opened = await attempt.run(ctx, body, stream=False)
    await charge(ctx, opened, Usage.from_openai(opened.response.get("usage")))
    return clean(ctx, opened.response)


async def charge(ctx: Ctx, opened: attempt.Opened, usage: Usage | None) -> None:
    ctx.cost_micro += await budget.settle(opened.reservation, usage, ctx.purpose, ctx.trace_id)
    if usage:
        ctx.prompt_tokens += usage.prompt
        ctx.completion_tokens += usage.completion


def text_of(response: dict) -> str:
    m = response["choices"][0]["message"]
    return json.dumps(m, ensure_ascii=False) if m.get("tool_calls") else m.get("content") or ""


def clean(ctx: Ctx, r: dict) -> dict:
    """One provider's reply in exactly OpenAI's shape, without provider-only fields."""
    choices = []
    for i, c in enumerate(r.get("choices") or [{"message": {"content": ""}}]):
        m = c.get("message") or {}
        msg = {"role": "assistant", "content": m.get("content")}
        if m.get("tool_calls"):
            msg["tool_calls"] = m["tool_calls"]
        fin = c.get("finish_reason") or "stop"
        choices.append({"index": i, "message": msg, "finish_reason": "tool_calls" if m.get("tool_calls") and fin == "stop" else fin})
    out = {"id": "chatcmpl-" + ctx.trace_id, "object": "chat.completion", "created": int(ctx.ts),
           "model": ctx.model.name if ctx.model else r.get("model"), "choices": choices}
    if r.get("usage"):
        out["usage"] = {k: v for k, v in r["usage"].items() if k.endswith("_tokens") or k.endswith("_details")}
    return out
