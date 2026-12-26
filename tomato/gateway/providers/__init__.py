"""The three adapters. All speak the OpenAI format; each has one or two quirks to smooth over."""
from ...common import settings
from .base import Provider

SKIP_SIGNATURE = "skip_thought_signature_validator"


class Groq(Provider):
    name = "groq"
    base_url = property(lambda self: settings.GROQ_BASE_URL)
    api_key = property(lambda self: settings.GROQ_API_KEY)

    def adapt(self, out: dict) -> dict:
        for m in out["messages"]:
            for tc in m.get("tool_calls") or []:
                tc.pop("extra_content", None)                    # Gemini's field; Groq rejects unknown ones
        if "gpt-oss" in out["model"]:
            out.setdefault("reasoning_effort", "low")            # less thinking: faster and cheaper
        else:
            out.pop("reasoning_effort", None)
        return out


class Gemini(Provider):
    name = "gemini"
    base_url = property(lambda self: settings.GEMINI_BASE_URL)
    api_key = property(lambda self: settings.GEMINI_API_KEY)

    def adapt(self, out: dict) -> dict:
        # Gemini signs its own tool calls and rejects history without a signature. A call made by another
        # provider has none, so after a mid-conversation failover we add Google's documented placeholder.
        for m in out["messages"]:
            for tc in m.get("tool_calls") or []:
                google = tc.setdefault("extra_content", {}).setdefault("google", {})
                google.setdefault("thought_signature", SKIP_SIGNATURE)
        out.pop("parallel_tool_calls", None)
        return out


class Mock(Provider):
    name = "mock"
    base_url = property(lambda self: settings.MOCK_BASE_URL)


_ALL = {p.name: p for p in (Groq(), Gemini(), Mock())}
REAL = ["groq", "gemini"]


def get(name: str) -> Provider:
    return _ALL[name]
