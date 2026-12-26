"""Check the model's words against the ledger before the customer reads them."""
import re
import unicodedata

from .tools import rs

AMOUNT = re.compile(r"(?:₹|\brs\.?|\binr)\s*([\d,]+(?:\.\d{1,2})?)|\b([\d,]+(?:\.\d{1,2})?)\s*(?:rupees?|rupaye|rupay|रुपये|रुपए)", re.I)
CLAIM = re.compile(r"\brefunded\b|\bcredited\b|\brefunds? (?:(?:of|for) [^.]{1,40}? )?(?:is|are|has been|have been|was|were) (?:\w+ )?(?:done|processed|issued|completed?|approved|initiated|made|paid)"
                   r"|\b(?:issued|processed|completed|initiated|approved) (?:a |the |your )?(?:full |partial )?refund|refund (?:ho gaya|ho gya|kar diya|kr diya|mil gaya)"
                   r"|रिफंड (?:\S+ ){0,3}?(?:हो गया|हो चुका|कर दिया|मिल गया)", re.I)
ORDER = re.compile(r"\bTOM-\d+\b", re.I)
SOFT = re.compile(r"\b(?:not|no|cannot|never|unable|if|once|would|could|can|may|nahi|nhi)\b|n['’]t\b|नहीं|अगर", re.I)
WAITING = re.compile(r"\breview|\bpending|\bteam\b|\bperson\b|\bapprov|जांच|समीक्षा", re.I)


def amounts(text: str) -> set[float]:
    return {float((a or b).replace(",", "")) for a, b in AMOUNT.findall(text) if (a or b).strip(",")}


def _plain(text: str) -> str:
    """One spelling for each Hindi word: no dot below a letter, and one way to write the sound in "refund"."""
    text = unicodedata.normalize("NFKC", text).replace("\u093c", "")
    return re.sub(r"र[िी]फ(?:ं|ण्|न्)ड", "रिफंड", text)


def claims(reply: str) -> list[str]:
    """The sentences that say a refund has already happened."""
    return [s for s in re.split(r"(?<=[.!?।\n])\s+", reply) if CLAIM.search(s) and not SOFT.search(s) and not s.rstrip().endswith("?")]


def matches_ledger(reply: str, refunds: list[dict], tool_texts: list[str]) -> bool:
    """Every ₹ amount must come from a tool result, and "refunded" must be true for the order it is said about."""
    reply = _plain(reply)
    if amounts(reply) - set().union({50.0, 500.0}, *map(amounts, tool_texts)):
        return False
    said = claims(reply)
    if not said:
        return True
    if refunds and refunds[-1]["status"] == "pending_review" and not WAITING.search(reply):
        return False
    paid = {r["order_id"].upper() for r in refunds if r["status"] == "paid"}
    anywhere = {x.upper() for x in ORDER.findall(reply)}
    for sentence in said:
        named = {x.upper() for x in ORDER.findall(sentence)}
        if named - paid or not (anywhere & paid if anywhere else paid):
            return False
    return True


def from_ledger(refunds: list[dict]) -> str:
    """A plain message built only from what the ledger says."""
    if not refunds:
        return "I could not finish that just now. No refund has been made yet, and I have passed your request to our support team."
    say = {"paid": "refunded", "pending_review": "under review by our team", "rejected": "reviewed and not approved"}
    lines = [f"{rs(r['amount_paise'])} for order {r['order_id']} ({', '.join(r['items']) or 'late delivery'}): {say[r['status']]}" for r in refunds]
    return "Here is what our records show:\n" + "\n".join(f"• {x}" for x in lines)
