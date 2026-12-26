"""Score a model's answer against the label a person wrote. No model judges another model."""
import re


def label_of(output: str, labels: list[str]) -> str | None:
    """The label in the answer, if exactly one is there as a whole word."""
    found = {x for x in labels if re.search(rf"(?<!\w){re.escape(x)}(?!\w)", output or "", re.I)}
    return found.pop() if len(found) == 1 else None


def percentile(values: list[int], q: float) -> int:
    s = sorted(values)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))] if s else 0


def summarise(rows: list[dict]) -> list[dict]:
    """One line per version and model."""
    out = []
    for v, m in sorted({(r["version"], r["model"]) for r in rows}):
        rs = [r for r in rows if (r["version"], r["model"]) == (v, m)]
        ms = [r["latency_ms"] for r in rs if r["latency_ms"]]
        out.append({"version": v, "model": m, "items": len(rs), "correct": sum(r["correct"] for r in rs),
                    "accuracy": round(sum(r["correct"] for r in rs) / len(rs), 4), "errors": sum(bool(r["error"]) for r in rs),
                    "p50_ms": percentile(ms, 0.5), "p95_ms": percentile(ms, 0.95),
                    "inr_per_100": round(sum(r["cost_micro"] for r in rs) / len(rs) * 100 / 1_000_000, 4)})
    return out
