"""Characters that break storage: NUL (Postgres refuses it) and half of a surrogate pair (not valid UTF-8)."""


def scrub(v):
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
