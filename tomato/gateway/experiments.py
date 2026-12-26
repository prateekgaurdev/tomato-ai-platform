"""A/B tests: split one route between two arms, and keep each user in the same arm."""
import hashlib

from .context import Ctx


def assign(experiment_id: str, user_key: str, split: int) -> str:
    """`split` is the percentage sent to B. Hashing means we never store who is in which arm."""
    n = int.from_bytes(hashlib.sha256(f"{experiment_id}:{user_key}".encode()).digest()[:8], "big") % 10_000
    return "B" if n < split * 100 else "A"


def enrol(ctx: Ctx, user: str | None) -> dict:
    """Put this request in an arm if its route has an experiment. Returns the arm's settings."""
    exp = next((e for e in ctx.team.experiments if e["route"] == ctx.route), None)
    if exp is None or ctx.pinned:
        return {}
    ctx.experiment_id, ctx.arm = exp["id"], assign(exp["id"], user or ctx.trace_id, exp["split"])
    arm = exp["arm_b"] if ctx.arm == "B" else exp["arm_a"]
    if arm.get("model"):
        ctx.first_choice = arm["model"]
    return arm
