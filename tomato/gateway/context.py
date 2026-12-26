"""Everything we know about one request while it is in flight."""
import time
from dataclasses import dataclass, field

from ..common.types import ModelRow, TeamConfig


@dataclass
class Ctx:
    trace_id: str
    team: TeamConfig
    body: dict
    t0: float = field(default_factory=time.perf_counter)
    ts: float = field(default_factory=time.time)
    purpose: str = "answer"
    pool: str = "api"                          # whose share of the daily calls: api, evals or shared (our demo pages)
    parent_id: str | None = None
    patient: bool = True                       # wait a few seconds for provider quota; helper calls do not
    pinned: bool = False                       # evals: this exact model or an error, never a fallback
    chaos: set[str] = field(default_factory=set)
    # routing
    requested_model: str = ""
    first_choice: str = ""                     # model to try first: the caller's, or the experiment arm's
    route: str = "default"
    policy: str = "cheapest"
    route_models: list[str] | None = None
    shadow: dict | None = None
    model: ModelRow | None = None
    attempts: list[dict] = field(default_factory=list)
    provider_ms: float = 0.0                   # time spent waiting for providers before the first byte
    # guardrails, cache, prompts, experiments
    redacted: bool = False                     # True once ctx.body holds only redacted text
    redactions: dict = field(default_factory=dict)
    cache_status: str = "bypass"
    cache_reason: str = ""
    prompt_name: str | None = None
    prompt_version: int | None = None
    prompt_values: str = ""
    experiment_id: str | None = None
    arm: str | None = None
    schema_repaired: bool = False
    # result
    stream: bool = False
    cost_micro: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    ttft_ms: float | None = None
    overhead_ms: float | None = None
    provider_ttft_ms: float | None = None

    def first_byte(self) -> None:
        """The hot path ends here: overhead is our time, with every wait for a provider taken out."""
        if self.ttft_ms is None:
            self.ttft_ms = (time.perf_counter() - self.t0) * 1000
            self.overhead_ms = max(0.0, self.ttft_ms - self.provider_ms)

    def headers(self) -> dict:
        h = {"X-Tomato-Trace-Id": self.trace_id, "X-Tomato-Cache": self.cache_status,
             "X-Tomato-Attempts": str(sum(not a.get("skipped") for a in self.attempts))}
        if self.cache_reason:
            h["X-Tomato-Cache-Reason"] = self.cache_reason
        if self.model:
            h |= {"X-Tomato-Provider": self.model.provider, "X-Tomato-Model": self.model.name}
        if self.cost_micro or self.cache_status == "hit":
            h["X-Tomato-Cost-Inr"] = f"{self.cost_micro / 1_000_000:.6f}"
        if self.overhead_ms is not None:
            h["X-Tomato-Overhead-Ms"] = f"{self.overhead_ms:.1f}"
        return h
