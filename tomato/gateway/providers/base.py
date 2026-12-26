"""What every provider adapter does: prepare the body, call, stream, and sort errors into kinds."""
import copy
import json
import math
import re
from collections.abc import AsyncIterator

import httpx

from ...common import settings
from ...common.types import ProviderError

# Only these fields are forwarded. `user` and `metadata` stay with us because they can identify a person.
FORWARD = ("temperature", "top_p", "stop", "tools", "tool_choice", "parallel_tool_calls", "response_format", "seed",
           "reasoning_effort", "presence_penalty", "frequency_penalty", "max_completion_tokens", "stream")
MESSAGE_FIELDS = ("role", "content", "name", "tool_calls", "tool_call_id")
FIRST_TOKEN_S, WHOLE_ANSWER_S, BETWEEN_TOKENS_S = 10, 25, 20
_http: httpx.AsyncClient | None = None


def http() -> httpx.AsyncClient:
    """One pooled client per process, so requests reuse open TLS connections."""
    global _http
    if _http is None:
        _http = httpx.AsyncClient(limits=httpx.Limits(max_connections=300, max_keepalive_connections=100),
                                  timeout=httpx.Timeout(WHOLE_ANSWER_S, connect=4))
    return _http


def error_from_status(status: int, text: str, headers) -> ProviderError:
    kind = "server" if status >= 500 else {429: "rate_limit", 401: "auth", 403: "auth", 404: "auth"}.get(status, "bad_request")
    for secret in (settings.GROQ_API_KEY, settings.GEMINI_API_KEY):
        if secret:
            text = text.replace(secret, "[hidden]")
    raw = text
    try:
        d = json.loads(text)
        d = d[0] if isinstance(d, list) else d
        text = d["error"]["message"] if isinstance(d.get("error"), dict) else text
        if d["error"].get("code") in ("json_validate_failed", "tool_use_failed"):      # the model's mistake, not the caller's
            kind = "bad_output"
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        pass
    retry = _retry_after(raw, headers) if kind == "rate_limit" else 0
    return ProviderError(kind, status, re.sub(r"\borg[_-]\w+", "[hidden]", str(text))[:300], retry)


def _retry_after(raw: str, headers) -> int:
    """Whole seconds until the provider will take calls again: from the header, or from the error text."""
    if "PerDay" in raw:
        return 900
    wait = 10.0
    try:
        wait = float(headers["retry-after"])
    except (KeyError, ValueError):
        if m := re.search(r'(?:"retryDelay":\s*"|(?:try again|retry) in )(?:(\d+)m(?!s))?([\d.]+)(m?)s', raw):
            wait = int(m[1] or 0) * 60 + float(m[2]) / (1000 if m[3] else 1)
    return min(900, max(1, math.ceil(wait)))


class Provider:
    name = ""

    @property
    def base_url(self) -> str:
        raise NotImplementedError

    @property
    def api_key(self) -> str:
        return ""

    def adapt(self, out: dict) -> dict:
        """Provider-specific changes. Subclasses override this."""
        return out

    def prepare(self, body: dict, model: str) -> dict:
        out = {k: copy.deepcopy(body[k]) for k in FORWARD if body.get(k) is not None}
        out["model"] = model
        out["messages"] = [{k: copy.deepcopy(m[k]) for k in MESSAGE_FIELDS if k in m} for m in body["messages"]]
        for m in out["messages"]:
            if m["role"] == "developer":
                m["role"] = "system"
        if out.get("stream"):
            out["stream_options"] = {"include_usage": True}       # we always need real token counts
        return self.adapt(out)

    def _request(self, body: dict, model: str) -> httpx.Request:
        timeout = httpx.Timeout(FIRST_TOKEN_S if body.get("stream") else WHOLE_ANSWER_S, connect=4)
        return http().build_request("POST", self.base_url + "/chat/completions", json=self.prepare(body, model),
                                    headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                                    timeout=timeout)

    async def _send(self, body: dict, model: str) -> httpx.Response:
        try:
            r = await http().send(self._request(body, model), stream=True)
            if r.status_code != 200:
                text = (await r.aread()).decode("utf8", "replace")
                await r.aclose()
                raise error_from_status(r.status_code, text, r.headers)
            return r
        except httpx.TimeoutException as e:
            raise ProviderError("timeout", 504, f"{self.name} did not answer in time") from e
        except httpx.HTTPError as e:
            raise ProviderError("connect", 502, f"could not reach {self.name}") from e

    async def complete(self, body: dict, model: str) -> dict:
        r = await self._send({**body, "stream": False}, model)
        try:
            return json.loads(await r.aread())
        except httpx.TimeoutException as e:
            raise ProviderError("timeout", 504, f"{self.name} did not answer in time") from e
        except (httpx.HTTPError, ValueError) as e:
            raise ProviderError("server", 502, f"{self.name} sent a broken answer") from e
        finally:
            await r.aclose()

    async def stream(self, body: dict, model: str) -> AsyncIterator[dict]:
        """Yield parsed chunks. Raises if the stream ends without a finish_reason: a cut is not an answer."""
        r = await self._send({**body, "stream": True}, model)
        finished = False
        try:
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("error"):
                    raise ProviderError("server", 502, f"{self.name} failed while answering")
                if any(c.get("finish_reason") for c in chunk.get("choices") or []):
                    finished = True
                yield chunk
        except httpx.TimeoutException as e:
            raise ProviderError("timeout", 504, f"{self.name} stopped answering") from e
        except (httpx.HTTPError, ValueError) as e:
            raise ProviderError("server", 502, f"{self.name} connection broke") from e
        finally:
            await r.aclose()
        if not finished:
            raise ProviderError("server", 502, f"{self.name} ended the stream early")
