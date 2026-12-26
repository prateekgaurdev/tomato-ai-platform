"""Compare the hard facts of two questions. Embeddings call "₹500" and "₹5,000" almost identical; code does not."""
import re
from dataclasses import dataclass

from .numberwords import WORDS
from .redact import normalise

_NOT_NUMBERS = {"do", "to", "sat", "tin", "oh", "o", "che", "ek", "one", "एक", "nau", "nou", "char"}   # common words too
_NUMBER_WORDS = {w: d for w, d in WORDS.items() if w not in _NOT_NUMBERS} | {
    "once": "1", "twice": "2", "thrice": "3", "half": "0.5", "aadha": "0.5", "आधा": "0.5"}
_NEGATION = re.compile(r"(?<!\w)(?:not|no|never|without|cannot|\w+n['’]t|dont|doesnt|cant|wont|isnt|nahi|nahin|nhi|mat|na|bina|"
                       r"नहीं|नही|मत|न|बिना)(?!\w)", re.I)

# Words in one group exclude each other. The same group with different words means a different question.
_GROUPS = [g.split() for g in """
enable disable
on off
start stop
open close
add remove
increase decrease raise lower
before after
maximum max minimum min
cheapest costliest expensive
buy sell cancel
allow block
login logout
first last
veg vegetarian vegan non-veg chicken mutton paneer egg fish
morning afternoon evening night
today tomorrow yesterday
monday tuesday wednesday thursday friday saturday sunday
january february march april may june july august september october november december
small medium large
hot cold
hindi english hinglish tamil telugu marathi bengali gujarati kannada malayalam punjabi urdu
""".strip().splitlines()]
_SAME = {"max": "maximum", "min": "minimum", "vegetarian": "veg", "costliest": "expensive", "enabled": "enable", "disabled": "disable",
         "opens": "open", "closes": "close", "opened": "open", "closed": "close", "starts": "start", "stops": "stop"}
_GROUP_OF = {w: i for i, g in enumerate(_GROUPS) for w in g}
_WORD = re.compile(r"non-veg|[a-z]+|[\u0900-\u0963\u0970-\u097f]+", re.I)
_TOKEN = re.compile(r"\d+(?:,\d{2,3})*(?:\.\d+)?|" + _WORD.pattern, re.I)
_CODE = re.compile(r"\b[A-Z]{2,5}\b")


@dataclass(frozen=True)
class Facts:
    numbers: tuple          # in the order they appear: "12 minus 7" is not "7 minus 12"
    negated: bool
    opposites: frozenset
    codes: tuple


def facts(text: str) -> Facts:
    t = normalise(text)[0]
    nums, words = [], []
    for w in _TOKEN.findall(t):
        if w[0].isdigit():
            v = w.replace(",", "")
            nums.append((v.rstrip("0").rstrip(".") if "." in v else v).lstrip("0") or "0")
            continue
        words.append(w.lower())
        if w.lower() in _NUMBER_WORDS:
            nums.append(_NUMBER_WORDS[w.lower()])
    words = [_SAME.get(w, w) for w in words]
    return Facts(tuple(nums), len(_NEGATION.findall(t)) % 2 == 1,
                 frozenset(w for w in words if w in _GROUP_OF), tuple(_CODE.findall(t)))


def conflict(a: Facts, b: Facts) -> str | None:
    """Why these two cannot share an answer, or None."""
    if a.numbers != b.numbers:
        return "order" if sorted(a.numbers) == sorted(b.numbers) else "numbers"
    if a.negated != b.negated:
        return "negation"
    for i in {_GROUP_OF[w] for w in a.opposites ^ b.opposites}:
        if {w for w in a.opposites if _GROUP_OF[w] == i} and {w for w in b.opposites if _GROUP_OF[w] == i}:
            return "opposites"
    if a.codes != b.codes and sorted(a.codes) == sorted(b.codes):       # "USD to INR" against "INR to USD"
        return "order"
    return None
