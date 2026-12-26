"""Small data types shared by the services."""
from dataclasses import dataclass, field
from typing import Literal


@dataclass(slots=True)
class TeamConfig:
    team_id: str
    key_id: str
    name: str
    kind: str
    rpm: int
    budget_micro: int | None
    budget_tokens: int | None
    period: str
    cache_enabled: bool
    cache_threshold: float
    cache_ttl_s: int
    blocked_topics: list[str]
    default_route: str
    allow_mock: bool
    pool: str
    expires_at: float | None
    routes: dict[str, dict] = field(default_factory=dict)
    experiments: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class ModelRow:
    name: str
    provider: str
    in_milli: int                  # price per token in 1/1000 micro-rupee
    out_milli: int
    quality: int
    seed_ms: int
    reasoning: bool


@dataclass(slots=True)
class Usage:
    prompt: int
    completion: int
    source: Literal["provider", "estimated"] = "provider"

    @classmethod
    def from_openai(cls, u: dict | None) -> "Usage | None":
        if not u or u.get("total_tokens") is None:
            return None
        p = int(u.get("prompt_tokens") or 0)
        # Some providers leave thinking tokens out of completion_tokens but bill them; total has everything.
        return cls(p, max(int(u.get("completion_tokens") or 0), int(u["total_tokens"]) - p))


@dataclass(slots=True)
class Reservation:
    id: str
    team_id: str
    budget_key: str
    period_key: str
    model: ModelRow
    prompt: int
    max_output: int
    micro: int


class ProviderError(Exception):
    """A failed provider call, sorted into the kinds the retry rules care about."""

    def __init__(self, kind: str, status: int = 0, message: str = "", retry_after: int = 0):
        super().__init__(message)
        self.kind, self.status, self.message, self.retry_after = kind, status, message, retry_after
