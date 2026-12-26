"""Hide personal data before anything else sees the request.

We match against a normalised copy (digits of any script become 0-9, invisible characters vanish) and keep
a map back to the original, so only the matched characters are replaced and the rest is left untouched.
"""
import json
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

from ..common.errors import ApiError
from .numberwords import fold, spoken_runs
from .providers.base import MESSAGE_FIELDS

SEP = r"[\s.\-()/_]{0,3}"
PHONE = re.compile(rf"(?<!\d)(?<!\d\.)(?:(?:\(?\+?|00){SEP}91{SEP}|0{SEP})?[6-9](?:{SEP}\d){{9}}(?!\d)")
PHONE_COMMA = re.compile(r"(?<![\d,])[6-9]\d{4},\d{5}(?!,?\d)")          # only as 5 and 5: other commas belong to amounts
CARD = re.compile(r"(?<!\d)[2-6](?:[ -]?\d){12,18}(?!\d)")
AADHAAR = re.compile(r"(?<!\d)(?<!\d{4}[\s-])(?:\d{4}[\s-]\d{4}[\s-]\d{4}|[2-9]\d{11})(?![\s-]?\d)")
PAN = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]{5}\d{4}[A-Za-z]|[A-Z]{3}[ABCFGHJKLPT][A-Z][\s-]\d{4}[\s-][A-Z])(?![A-Za-z0-9])")
PAN_LABELLED = re.compile(r"\bpan\b\W{0,3}(?:(?:card|number|no|is)\W{0,3}){0,3}([a-z]{5}[\s-]?\d{4}[\s-]?[a-z])(?![a-z0-9])", re.I)
EMAIL_LEFT = re.compile(r"[\w.%+\-]{1,64}\Z")
EMAIL_RIGHT = re.compile(r"@[\w\-]{1,63}(?:\.[\w\-]{2,63}){1,4}")
EMAIL_SPOKEN = re.compile(r"(?<!\S)[\w.+\-]{2,64}\s(?:at|\[at\]|\(at\)|एट|ऐट)\s[\w\-]{2,40}\s(?:dot|\[dot\]|\(dot\)|डाट|डॉट)\s"
                          r"(?:com|in|co|org|net|io|काम|कॉम|इन)(?:\s(?:dot|डाट|डॉट)\s(?:in|इन))?(?!\S)", re.I)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass
class RedactionState:
    counts: dict[str, int] = field(default_factory=dict)
    seen: dict[tuple[str, str], str] = field(default_factory=dict)
    numbers: dict[str, int] = field(default_factory=dict)

    def placeholder(self, kind: str, value: str) -> str:
        """The same value always gets the same placeholder, so the model can still tell two numbers apart."""
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if (kind, value) not in self.seen:
            self.numbers[kind] = self.numbers.get(kind, 0) + 1
            self.seen[kind, value] = f"[{kind}_{self.numbers[kind]}]"
        return self.seen[kind, value]


@lru_cache(maxsize=8192)
def _norm(ch: str) -> str:
    if unicodedata.category(ch) == "Cf" or ch == "\u034f":          # zero-width and other invisible characters
        return ""
    if unicodedata.category(ch) == "Pd" or ch == "\u2212":           # every kind of dash
        return "-"
    digit = unicodedata.digit(ch, None)
    if digit is not None:
        return str(digit)
    return "".join(fold(c) for c in unicodedata.normalize("NFKC", ch))


def normalise(s: str) -> tuple[str, list[int] | None]:
    if s.isascii():
        return s, None
    out, where = [], []
    for i, ch in enumerate(s):
        n = ch if ch.isascii() else _norm(ch)
        out.append(n)
        where.extend([i] * len(n))
    return "".join(out), where


def _luhn(d: str) -> bool:
    total = sum(int(c) if i % 2 == 0 else sum(divmod(int(c) * 2, 10)) for i, c in enumerate(reversed(d)))
    return total % 10 == 0


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _find(t: str) -> list[tuple[int, int, str, str]]:
    """Every (start, end, kind, value) in normalised text. Earlier rules win where two overlap."""
    found: list[tuple[int, int, str, str]] = []
    taken = bytearray(len(t))                                  # 1 where an earlier rule already matched

    def add(a: int, b: int, kind: str, value: str) -> None:
        if taken.find(1, a, b) < 0:
            taken[a:b] = b"\1" * (b - a)
            found.append((a, b, kind, value))

    at = t.find("@")
    while at >= 0:
        left, right = EMAIL_LEFT.search(t, max(0, at - 64), at), EMAIL_RIGHT.match(t, at)
        if left and right:
            add(left.start(), right.end(), "EMAIL", t[left.start():right.end()].lower())
        at = t.find("@", at + 1)
    for m in EMAIL_SPOKEN.finditer(t):
        add(m.start(), m.end(), "EMAIL", m.group().lower())
    if re.search(r"\d", t):
        for m in CARD.finditer(t):
            if _luhn(_digits(m.group())):
                add(m.start(), m.end(), "CARD", _digits(m.group()))
        for m in PHONE.finditer(t):
            if not DATE.search(t, max(0, m.start() - 5), m.end()):
                add(m.start(), m.end(), "PHONE", _digits(m.group())[-10:])
        for m in PHONE_COMMA.finditer(t):
            add(m.start(), m.end(), "PHONE", _digits(m.group()))
        for m in AADHAAR.finditer(t):
            add(m.start(), m.end(), "AADHAAR", _digits(m.group()))
        for m in PAN.finditer(t):
            add(m.start(), m.end(), "PAN", re.sub(r"\W", "", m.group()).upper())
        for m in PAN_LABELLED.finditer(t):
            add(m.start(1), m.end(1), "PAN", re.sub(r"\W", "", m.group(1)).upper())
    for a, b, d in spoken_runs(t):
        add(a, b, *(("AADHAAR", d) if len(d) == 12 and not d.startswith("91") else ("PHONE", d[-10:])))
    return sorted(found)


def redact_text(s: str, state: RedactionState) -> str:
    if not s:
        return s
    norm, where = normalise(s)
    out, last = [], 0
    for a, b, kind, value in _find(norm):
        start, end = (a, b) if where is None else (where[a], where[b - 1] + 1)
        while a < b and norm[a].isspace():                      # a "+91" rule may begin on a space
            a, start = a + 1, start + 1
        out += [s[last:start], state.placeholder(kind, value)]
        last = end
    return "".join(out) + s[last:] if out else s


def _walk(v, state: RedactionState, skip: frozenset = frozenset()):
    """Redact every string, number and key inside a JSON value. `skip` names plain text that must stay, like a tool's name."""
    if isinstance(v, str):
        return redact_text(v, state)
    if isinstance(v, dict):
        return {redact_text(str(k), state): x if k in skip and isinstance(x, str) else _walk(x, state, skip) for k, x in v.items()}
    if isinstance(v, list):
        return [_walk(x, state, skip) for x in v]
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) >= 10**9:
        t = redact_text(str(v), state)
        return v if t == str(v) else t
    return v


def _json_or_text(s: str, state: RedactionState) -> str:
    """Keep JSON valid: a phone number stored as a bare number must become a quoted placeholder."""
    if s.lstrip()[:1] in ("{", "["):
        try:
            before = json.loads(s)
        except ValueError:
            return redact_text(s, state)
        after = _walk(before, state)
        return s if after == before else json.dumps(after, ensure_ascii=False)
    return redact_text(s, state)


def _signature(extra) -> str | None:
    """Gemini's own mark on a tool call. It must go back unchanged."""
    google = extra.get("google") if isinstance(extra, dict) else None
    s = google.get("thought_signature") if isinstance(google, dict) else None
    return s if isinstance(s, str) else None


def redact_body(body: dict) -> tuple[dict, RedactionState]:
    """A copy of the request with every text field redacted. IDs that link tool calls are left alone.
    Fields we do not know are dropped, so nothing can travel in them."""
    st, msgs = RedactionState(), []
    for i, m in enumerate(body.get("messages") or []):
        m = {k: m[k] for k in MESSAGE_FIELDS if k in m}
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = _json_or_text(c, st) if m["role"] == "tool" else redact_text(c, st)
        elif isinstance(c, list):
            parts = []
            for p in c:
                if not isinstance(p, dict) or p.get("type") not in ("text", "refusal"):
                    raise ApiError(400, "unsupported_content", "Only text is supported. We cannot remove personal data from images, "
                                   "audio or files, so we do not forward them.", param=f"messages[{i}].content")
                parts.append(_walk(p, st, frozenset({"type"})))
            m["content"] = parts
        if m.get("name"):
            m["name"] = redact_text(str(m["name"]), st)
        if m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else None
                if fn is None or not isinstance(fn, dict):
                    raise ApiError(400, "invalid_request", f"messages[{i}].tool_calls has a wrong shape.", param=f"messages[{i}].tool_calls")
                args = fn.get("arguments")
                args = args if isinstance(args, str) else json.dumps(args or {})
                call = {k: tc[k] for k in ("id", "type", "index") if k in tc} | {"function": {"name": fn.get("name"), "arguments": _json_or_text(args, st)}}
                if signature := _signature(tc.get("extra_content")):
                    call["extra_content"] = {"google": {"thought_signature": signature}}
                calls.append(call)
            m["tool_calls"] = calls
        msgs.append(m)
    out = {**body, "messages": msgs}
    names = frozenset({"name", "pattern", "type"})
    for k in ("tools", "response_format", "metadata", "user", "prompt_ref", "stop"):
        if body.get(k) is not None:
            out[k] = _walk(body[k], st, names if k in ("tools", "response_format") else frozenset())
    return out, st
