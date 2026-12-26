"""Nine small real requests a day, three from each demo team. They keep yesterday's numbers real and prove the link works."""
import logging
import time

import httpx

from ..common import db, settings
from ..common.redis import client
from ..common.sample import MESSAGES, PROMPT
from ..gateway.budget import period_key

log = logging.getLogger("tomato.daily")


def requests_for(team: str, day: int) -> list[dict]:
    if team == "Customer support":
        return [{"model": "auto", "messages": [], "user": f"daily-{day}-{i}", "max_tokens": 50,
                 "prompt_ref": {"name": PROMPT, "variables": {"message": MESSAGES[(day * 3 + i) % len(MESSAGES)][0]}}} for i in range(3)]
    if team == "Restaurant search":
        q = "Which Indian dishes are both vegan and high in protein?"
        ask = [q, q, "Name three breakfast dishes from Tamil Nadu."]
    else:
        ask = ["Write one appetising line for a menu: masala dosa.", "Write one appetising line for a menu: rajma chawal.", "Suggest a name for a small biryani shop."]
    return [{"model": "auto", "max_tokens": 120, "messages": [{"role": "user", "content": t}]} for t in ask]


async def run() -> None:
    now = time.time()
    if not await client().set(f"daily:{period_key('day', now)}", "1", nx=True, ex=2 * 86400):
        return
    teams = await (await db.pool()).fetch("select id::text, name from teams where name = any($1) and kind='demo'",
                                          ["Customer support", "Restaurant search", "Menu writing"])
    ok = 0
    async with httpx.AsyncClient(timeout=70) as http:
        for t in teams:
            for body in requests_for(t["name"], int(now // 86400)):
                r = await http.post(settings.GATEWAY_URL + "/v1/chat/completions", json=body, headers={
                    "Authorization": f"Bearer {settings.INTERNAL_KEY}", "X-Tomato-On-Behalf": t["id"]})
                ok += r.status_code == 200
    log.info("daily check: %d of %d requests succeeded", ok, 3 * len(teams))
