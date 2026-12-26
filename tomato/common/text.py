"""Text and JSON from outside, made safe for everything behind us."""
import json
import math

MAX_DEPTH = 100


def _float(s: str) -> float:
    f = float(s)
    if math.isinf(f):
        raise ValueError("number too large")
    return f


def _constant(s: str):
    raise ValueError(f"{s} is not JSON")


def read_json(raw: bytes | str):
    """Parse JSON. ValueError for anything Python accepts but other systems do not: NaN, infinity, absurd nesting."""
    try:
        v = json.loads(raw, parse_float=_float, parse_constant=_constant)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    level = [v]
    for _ in range(MAX_DEPTH):
        level = [x for y in level if isinstance(y, (dict, list)) for x in (y.values() if isinstance(y, dict) else y)]
        if not level:
            return scrub(v) if (b"\\u" if isinstance(raw, bytes) else "\\u") in raw else v
    raise ValueError("nested too deeply")


def scrub(v):
    """Remove what breaks storage: NUL (Postgres refuses it) and half of a surrogate pair (not valid UTF-8)."""
    if isinstance(v, str):
        if "\x00" in v:
            v = v.replace("\x00", "")
        try:
            v.encode()
            return v
        except UnicodeEncodeError:
            return v.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(v, dict):
        return {scrub(k): scrub(x) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x) for x in v]
    return v
