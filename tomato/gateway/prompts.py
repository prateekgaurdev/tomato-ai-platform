"""Use a stored prompt by name. The live version is a pointer, so promoting one needs no deploy."""
import json
import re

from ..common import db
from ..common.errors import ApiError
from ..common.redis import client
from .context import Ctx

VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def _key(team_id: str, name: str) -> str:
    return f"cfg:prompt:{team_id}:{name}"


async def publish_prompt(team_id: str, name: str) -> None:
    await client().delete(_key(team_id, name))


async def load(team_id: str, name: str) -> dict | None:
    if hit := await client().get(_key(team_id, name)):
        return json.loads(hit)
    rows = await (await db.pool()).fetch(
        """select p.live_version, v.version, v.template from prompts p join prompt_versions v on v.prompt_id = p.id
           where p.team_id = $1::uuid and p.name = $2""", team_id, name)
    if not rows:
        return None
    d = {"live": rows[0]["live_version"], "versions": {str(r["version"]): r["template"] for r in rows}}
    await client().set(_key(team_id, name), json.dumps(d), ex=300)
    return d


def fill(template: str, variables: dict) -> str:
    missing = sorted({v for v in VAR.findall(template) if v not in variables})
    if missing:
        raise ApiError(400, "missing_prompt_variable", f"The prompt needs these variables: {', '.join(missing)}.", param="prompt_ref.variables")
    return VAR.sub(lambda m: str(variables[m.group(1)]), template)


async def apply(ctx: Ctx, body: dict, arm_version: int | None) -> dict:
    """Replace prompt_ref with the rendered text: first as the system message, or alone if there is nothing else."""
    ref = body.get("prompt_ref")
    if ref is None:
        return body
    name, variables = ref.get("name"), ref.get("variables") or {}
    if not isinstance(name, str) or not isinstance(variables, dict):
        raise ApiError(400, "invalid_request", "prompt_ref needs a 'name' and optional 'variables'.", param="prompt_ref")
    p = await load(ctx.team.team_id, name)
    if p is None:
        raise ApiError(400, "prompt_not_found", f"Your team has no prompt called '{name[:80]}'.", param="prompt_ref.name")
    version = ref.get("version") or arm_version or p["live"]
    template = p["versions"].get(str(version))
    if template is None:
        what = f"has no version {version}" if version else "has no live version yet"
        raise ApiError(400, "prompt_not_found", f"The prompt '{name[:80]}' {what}.", param="prompt_ref.version")
    ctx.prompt_name, ctx.prompt_version = name, int(version)
    ctx.prompt_values = " ".join(str(v) for v in variables.values())
    text = fill(template, variables)
    role = "system" if body["messages"] else "user"
    return {**{k: v for k, v in body.items() if k != "prompt_ref"}, "messages": [{"role": role, "content": text}, *body["messages"]]}
