"""The control plane: teams, keys, prompts, evals, dashboard, lab and MCP. Live traffic does not need it."""
import pathlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..common import errors
from ..common.redis import client
from . import admin_api, eval_hooks, lab, mcp_server, public_api

HERE = pathlib.Path(__file__).parent


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp_server.server.session_manager.run():
        yield


app = FastAPI(title="Tomato control plane", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
errors.install(app)
app.include_router(eval_hooks.router)
app.include_router(admin_api.router)
app.include_router(lab.router)
app.include_router(public_api.router)
app.router.routes.append(mcp_server.route)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz():
    await client().ping()
    return {"ok": True}


@app.api_route("/", methods=["GET", "HEAD"])
async def home():
    return FileResponse(HERE / "templates" / "home.html")


@app.api_route("/lab", methods=["GET", "HEAD"])
async def lab_page():
    return FileResponse(HERE / "templates" / "lab.html")


@app.api_route("/admin", methods=["GET", "HEAD"])
async def admin_page():
    return FileResponse(HERE / "templates" / "admin.html")
