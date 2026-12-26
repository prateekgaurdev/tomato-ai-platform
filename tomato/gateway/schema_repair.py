"""Structured output: check the answer against the caller's JSON schema, and ask once for a fix."""
import json
import re
from collections.abc import Awaitable, Callable

import regex
from jsonschema import exceptions, validators
from referencing import Registry
from referencing.exceptions import Unresolvable

from ..common.errors import ApiError
from .context import Ctx


def _pattern(validator, pattern, instance, schema):
    """The caller writes the pattern, so give it a time limit: a bad regex could otherwise stall the process."""
    if validator.is_type(instance, "string"):
        try:
            if not regex.search(pattern, instance, timeout=0.05):
                yield exceptions.ValidationError(f"{instance!r} does not match {pattern!r}")
        except TimeoutError:
            yield exceptions.ValidationError(f"the pattern {pattern!r} takes too long to check")


def _validator(schema: dict):
    base = validators.validator_for(schema, default=validators.Draft202012Validator)
    base.check_schema(schema)
    return validators.extend(base, {"pattern": _pattern})(schema, registry=Registry())     # never fetches a remote $ref


def prepare(body: dict) -> tuple[dict, object | None]:
    """Turn a json_schema request into plain JSON mode plus instructions, which both providers support."""
    rf = body.get("response_format") or {}
    if rf.get("type") != "json_schema":
        return body, None
    schema = (rf.get("json_schema") or {}).get("schema") if isinstance(rf.get("json_schema"), dict) else None
    try:
        if not isinstance(schema, dict) or len(json.dumps(schema)) > 50_000:
            raise exceptions.SchemaError("response_format.json_schema.schema must be a JSON schema object under 50 KB")
        validator = _validator(schema)
    except (exceptions.SchemaError, regex.error, RecursionError) as e:
        raise ApiError(400, "invalid_schema", f"The JSON schema is not valid: {str(e).splitlines()[0][:200]}",
                       param="response_format") from None
    rules = {"role": "system", "content": "Reply with one JSON value and nothing else: no explanation, no code fence. "
             "It must match this JSON schema:\n" + json.dumps(schema, ensure_ascii=False)}
    msgs = body["messages"]
    at = next((i for i, m in enumerate(msgs) if m["role"] not in ("system", "developer")), len(msgs))
    out = {**body, "messages": [*msgs[:at], rules, *msgs[at:]], "response_format": {"type": "json_object"}}
    if body.get("tools"):
        out.pop("response_format")                         # providers refuse JSON mode together with tools
    return out, validator


def read_json(text: str):
    """Accept JSON with a code fence or a little text around it."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    start, end = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=0), max(text.rfind("}"), text.rfind("]"))
    for t in (text, fenced.group(1).strip() if fenced else None, text[start:end + 1]):
        if t:
            try:
                return t, json.loads(t)
            except ValueError:
                continue
    raise ValueError("the reply is not valid JSON")


def problems(validator, text: str) -> tuple[str, list[str]]:
    try:
        clean, value = read_json(text)
        errs = sorted(validator.iter_errors(value), key=lambda e: list(map(str, e.absolute_path)))[:5]
        return clean, [f"at {'/'.join(map(str, e.absolute_path)) or 'the top level'}: {e.message[:200]}" for e in errs]
    except (ValueError, RecursionError) as e:
        return text, [str(e)[:200]]
    except (Unresolvable, exceptions._WrappedReferencingError):
        raise ApiError(400, "invalid_schema", "The JSON schema uses a $ref that is not inside the schema itself.",
                       param="response_format") from None


async def ensure_valid(ctx: Ctx, body: dict, validator, response: dict, complete: Callable[[Ctx, dict], Awaitable[dict]]) -> dict:
    msg = response["choices"][0]["message"]
    if msg.get("tool_calls"):
        return response
    text, errs = problems(validator, msg.get("content") or "")
    if errs:
        ctx.schema_repaired = True
        fix = {**body, "messages": [*body["messages"], {"role": "assistant", "content": (msg.get("content") or "(empty)")[:20_000]},
                                    {"role": "user", "content": "That reply did not match the schema:\n- " + "\n- ".join(errs)
                                     + "\nSend the corrected JSON only."}]}
        before, ctx.purpose = ctx.purpose, "repair"
        first_usage = response.get("usage") or {}
        try:
            response = await complete(ctx, fix)
        finally:
            ctx.purpose = before
        if response.get("usage"):                          # the caller pays for both calls, so report both
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                response["usage"][k] = response["usage"].get(k, 0) + first_usage.get(k, 0)
        text, errs = problems(validator, response["choices"][0]["message"].get("content") or "")
        if errs:
            raise ApiError(422, "schema_validation_failed", "The model's answer did not match your JSON schema, even after one "
                           "repair: " + "; ".join(errs))
    response["choices"][0]["message"]["content"] = text
    return response
