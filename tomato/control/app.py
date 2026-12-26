"""The control plane: teams, keys, prompts, evals, dashboard, lab and MCP."""
from fastapi import FastAPI

from ..common import errors
from ..common.redis import client
from . import eval_hooks

app = FastAPI(title="Tomato control plane", docs_url=None, redoc_url=None, openapi_url=None)
errors.install(app)
app.include_router(eval_hooks.router)


@app.get("/healthz")
async def healthz():
    await client().ping()
    return {"ok": True}
