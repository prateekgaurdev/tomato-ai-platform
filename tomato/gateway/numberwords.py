"""Find phone numbers spelled out in words: "nau aath saat...", "नौ आठ सात...", "nine double eight...".

Each word becomes digits, words next to each other are joined, and a run of 10 or more digits is a match.
Ten is the length of an Indian mobile number, so "ek do teen pizza" is never touched.
"""
import re
import unicodedata

_DIGITS = [
    "zero oh shunya shoonya sunya जीरो जेरो शून्य सिफर",
    "one ek वन एक",
    "two do टू दो",
    "three teen tin थ्री तीन",
    "four char chaar फोर चार",
    "five paanch panch paach फाइव पांच पाच",
    "six chhe che chhah chah cheh chhai सिक्स छह छः छे छ",
    "seven saat sat सेवन सात",
    "eight aath ath aat एट आठ",
    "nine nau nou नाइन नौ",
]
_TENS = {"twenty": 2, "thirty": 3, "forty": 4, "fifty": 5, "sixty": 6, "seventy": 7, "eighty": 8, "ninety": 9}
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
# Hindi has its own word for every number up to 99, and people read phone numbers out in pairs.
_HINDI_10_99 = """दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस
बीस इक्कीस बाईस तेईस चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस उनतीस
तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस
चालीस इकतालीस बयालीस तैंतालीस चौवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास
पचास इक्यावन बावन तिरपन चौवन पचपन छप्पन सत्तावन अट्ठावन उनसठ
साठ इकसठ बासठ तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर
सत्तर इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उनासी
अस्सी इक्यासी बयासी तिरासी चौरासी पचासी छियासी सतासी अट्ठासी नवासी
नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे छियानवे सत्तानवे अट्ठानवे निन्यानवे""".split()
_REPEAT = {"double": 2, "dabal": 2, "डबल": 2, "triple": 3, "tripal": 3, "ट्रिपल": 3}


def fold(ch: str) -> str:
    """Spelling variants that sound the same: drop the nukta dot, treat chandrabindu as anusvara."""
    return "" if ch == "\u093c" else "\u0902" if ch == "\u0901" else ch


def _key(w: str) -> str:
    return "".join(fold(c) for c in unicodedata.normalize("NFKC", w)).lower()


WORDS: dict[str, str] = {_key(w): str(d) for d, line in enumerate(_DIGITS) for w in line.split()}
WORDS |= {w: str(10 + i) for i, w in enumerate(_TEENS)}
WORDS |= {_key(w): str(10 + i) for i, w in enumerate(_HINDI_10_99)}
_REPEAT = {_key(k): v for k, v in _REPEAT.items()}

_TOKEN = re.compile(r"\d+|[a-z]+|[\u0900-\u0963\u0970-\u097f]+", re.I)
_GAP = re.compile(r"[\s,.\-/()|:;]*\Z")
MIN_DIGITS = 10


def spoken_runs(text: str) -> list[tuple[int, int, str]]:
    """(start, end, digits) for each run. `text` must already be normalised."""
    runs, digits, start, end, worded, repeat, tens = [], "", 0, 0, False, 1, None

    def close() -> None:
        nonlocal digits, worded, repeat, tens
        if worded and len(digits) >= MIN_DIGITS:
            runs.append((start, end, digits))
        digits, worded, repeat, tens = "", False, 1, None

    for m in _TOKEN.finditer(text):
        w = m.group().lower()
        if digits and not _GAP.match(text[end:m.start()]):
            close()
        if w in _REPEAT:
            if not digits:
                start = m.start()
            repeat, tens = _REPEAT[w], None
            if digits:
                end = m.end()
            continue
        if w in _TENS:
            d, is_tens = str(_TENS[w]) + "0", True
        elif w.isdigit():
            d, is_tens = w, False
        elif w in WORDS:
            d, is_tens = WORDS[w], False
        else:
            close()
            continue
        if not digits and repeat == 1:
            start = m.start()
        if tens and len(d) == 1 and d != "0" and not is_tens:       # "ninety eight" is 98, not 908
            digits = digits[:-1] + d
        else:
            digits += d * repeat
        worded = worded or not w.isdigit()
        end, repeat, tens = m.end(), 1, is_tens
    close()
    return runs
