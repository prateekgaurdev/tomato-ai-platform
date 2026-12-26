"""Streaming to the client.

A separate task reads the provider and fills a queue; the HTTP response empties it. If the client leaves,
the task keeps reading for up to 20 seconds, because the token count we must charge comes at the very end.
"""
import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable

from ..common.types import ProviderError, Usage
from .attempt import Opened
from .context import Ctx
from .providers.base import BETWEEN_TOKENS_S

AFTER_LEAVING_S = 20
_running: set[asyncio.Task] = set()


def event(d: dict) -> bytes:
    return b"data: " + json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"


class Collector:
    """Rebuilds the full message from chunks, and makes every provider's chunks look the same."""

    def __init__(self, ctx: Ctx, want_usage: bool):
        self.base = {"id": "chatcmpl-" + ctx.trace_id, "object": "chat.completion.chunk", "created": int(ctx.ts),
                     "model": ctx.model.name if ctx.model else ctx.requested_model}
        self.want_usage = want_usage
        self.text, self.finish, self.usage = [], None, None
        self.tools: dict[int, dict] = {}
        self._index: dict[str, int] = {}
        self.role_sent = False

    def _tool(self, tc: dict) -> dict:
        """Gemini may number parallel calls all as 0. Give each call id its own index."""
        i = tc.get("index") or 0
        if tc.get("id"):
            if tc["id"] not in self._index:
                self._index[tc["id"]] = i if i not in self.tools else max(self.tools) + 1
            i = self._index[tc["id"]]
        elif self.tools and i not in self.tools:
            i = max(self.tools)
        t = self.tools.setdefault(i, {"id": tc.get("id"), "type": "function", "function": {"name": "", "arguments": ""}})
        fn = tc.get("function") or {}
        t["function"]["name"] += fn.get("name") or ""
        t["function"]["arguments"] += fn.get("arguments") or ""
        if tc.get("extra_content"):
            t["extra_content"] = tc["extra_content"]
        return {**tc, "index": i}

    def feed(self, chunk: dict) -> bytes | None:
        """Take one provider chunk, return the chunk to send (or None)."""
        self.usage = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage") or self.usage
        choice = next(iter(chunk.get("choices") or []), None)
        if not choice:
            return None
        d, delta = choice.get("delta") or {}, {}
        if not self.role_sent:
            delta["role"], self.role_sent = "assistant", True
        if d.get("content"):
            delta["content"] = d["content"]
            self.text.append(d["content"])
        if d.get("tool_calls"):
            delta["tool_calls"] = [self._tool(tc) for tc in d["tool_calls"]]
        fin = choice.get("finish_reason")
        if fin:
            self.finish = fin = "tool_calls" if self.tools and fin == "stop" else fin
        if not delta and not fin:
            return None
        return event({**self.base, "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]})

    def tail(self) -> bytes:
        u = self.usage or {}
        clean = {k: u.get(k, 0) for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
        return (event({**self.base, "choices": [], "usage": clean}) if self.want_usage else b"") + DONE

    def message(self) -> dict:
        m = {"role": "assistant", "content": "".join(self.text) or None}
        if self.tools:
            m["tool_calls"] = [self.tools[i] for i in sorted(self.tools)]
        return m


def pump(ctx: Ctx, opened: Opened, want_usage: bool, on_finish: Callable) -> AsyncIterator[bytes]:
    """Start the reading task and return the byte stream. on_finish(collector, error) runs exactly once."""
    out: asyncio.Queue = asyncio.Queue()
    left = asyncio.Event()
    col = Collector(ctx, want_usage)

    async def read() -> None:
        err: ProviderError | None = None
        deadline = None
        try:
            for c in opened.first:
                if b := col.feed(c):
                    out.put_nowait(b)
            while True:
                if left.is_set() and deadline is None:
                    deadline = time.monotonic() + AFTER_LEAVING_S
                wait = BETWEEN_TOKENS_S if deadline is None else max(0.01, deadline - time.monotonic())
                try:
                    c = await asyncio.wait_for(anext(opened.rest), wait)
                except StopAsyncIteration:
                    break
                b = col.feed(c)
                if b and not left.is_set():
                    out.put_nowait(b)
            out.put_nowait(col.tail())
        except (ProviderError, asyncio.TimeoutError) as e:
            err = e if isinstance(e, ProviderError) else ProviderError("timeout", 504, "the provider went silent")
            # Some text is already with the client, so switching models now would corrupt it. Say so instead.
            out.put_nowait(event({"error": {"message": "The provider stopped before finishing. This answer is incomplete.",
                                            "type": "api_error", "code": "upstream_stream_interrupted", "param": None}}))
        finally:
            try:
                await on_finish(col, Usage.from_openai(col.usage), err)
            finally:
                out.put_nowait(None)

    task = asyncio.create_task(read())
    _running.add(task)
    task.add_done_callback(_running.discard)

    async def body() -> AsyncIterator[bytes]:
        try:
            ctx.first_byte()
            while (b := await out.get()) is not None:
                yield b
        finally:
            left.set()
    return body()


async def replay(ctx: Ctx, response: dict, want_usage: bool) -> AsyncIterator[bytes]:
    """Stream an answer we already have in full (a cache hit, or a schema-checked reply)."""
    col = Collector(ctx, want_usage)
    col.base["model"] = response.get("model") or col.base["model"]
    choice = response["choices"][0]
    msg, words = choice["message"], (choice["message"].get("content") or "").split(" ")
    pieces = [w if i == 0 else " " + w for i, w in enumerate(words)]
    ctx.first_byte()
    for i in range(0, len(pieces), 4):
        if b := col.feed({"choices": [{"delta": {"content": "".join(pieces[i:i + 4])}}]}):
            yield b
    if msg.get("tool_calls"):
        yield col.feed({"choices": [{"delta": {"tool_calls": [{**t, "index": i} for i, t in enumerate(msg["tool_calls"])]}}]})
    yield col.feed({"choices": [{"delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]})
    col.usage = response.get("usage")
    yield col.tail()


async def wait_for_running(timeout: float = 20) -> None:
    if _running:
        await asyncio.wait(_running, timeout=timeout)
