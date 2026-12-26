"""Every setting comes from the environment. No defaults for secrets in production."""
import os


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


DATABASE_URL = _env("DATABASE_URL", "postgresql://tomato:test@127.0.0.1:55432/tomato_test")
DATABASE_URL_RO = _env("DATABASE_URL_RO", DATABASE_URL)
REDIS_URL = _env("REDIS_URL", "redis://127.0.0.1:56379/0")

GROQ_API_KEY = _env("GROQ_API_KEY")
GEMINI_API_KEY = _env("GEMINI_API_KEY")
GROQ_BASE_URL = _env("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GEMINI_BASE_URL = _env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
MOCK_BASE_URL = _env("MOCK_BASE_URL", "http://mockllm:8100/mock")

EVAL_HOOKS = _env("EVAL_HOOKS", "false").lower() == "true"
USD_INR = float(_env("USD_INR", "90"))

GATEWAY_URL = _env("GATEWAY_URL", "http://gateway:8000")
AGENT_URL = _env("AGENT_URL", "http://agent:8002")
PUBLIC_URL = _env("PUBLIC_URL", "http://localhost")

INTERNAL_KEY = _env("INTERNAL_KEY")            # lets our own services act for a team; never leaves the server
AGENT_GATEWAY_KEY = _env("AGENT_GATEWAY_KEY")  # the refund agent's ordinary team key
SESSION_SECRET = _env("SESSION_SECRET", "dev-only")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")
JUDGE_PASSWORD = _env("JUDGE_PASSWORD")
MCP_TOKEN = _env("MCP_TOKEN")
READONLY_DB_PASSWORD = _env("READONLY_DB_PASSWORD")

# Daily calls we allow ourselves per provider. Below the provider's own quota on purpose.
PROVIDER_DAILY_CALLS = {
    "groq": int(_env("GROQ_DAILY_CALLS", "2000")),
    "gemini": int(_env("GEMINI_DAILY_CALLS", "3000")),
    "mock": 10_000_000,
}
SHARED_POOL_PCT = 40                           # lab, agent, evals and shadow may use this much of the cap
PLATFORM_DAILY_CAP_MICRO = int(float(_env("PLATFORM_DAILY_CAP_INR", "500")) * 1_000_000)
