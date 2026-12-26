"""The four things the model may ask for. None of them accepts an amount or a customer."""
import json

from . import ledger
from .policy import REASONS


def rs(paise: int) -> str:
    return f"₹{paise // 100:,}" + (f".{paise % 100:02d}" if paise % 100 else "")


_ORDER = {"order_id": {"type": "string", "description": "Like TOM-1001"}}
_CLAIM = {**_ORDER, "item_ids": {"type": "array", "items": {"type": "integer"}, "description": "Item numbers from get_order. Empty for a late order."},
          "reason": {"type": "string", "enum": list(REASONS)}}


def _fn(name: str, description: str, props: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": list(props)}}}


SPECS = [
    _fn("get_order", "Look up one of this customer's orders: items, prices, delivery time and any refunds.", _ORDER),
    _fn("check_refund", "Ask what the refund policy allows, without paying anything.", _CLAIM),
    _fn("issue_refund", "Make the refund. The system works out the amount. Calling it again never pays twice.", _CLAIM),
    _fn("escalate", "Pass the customer to a person.", {**_ORDER, "reason": {"type": "string"}}),
]


async def run(c: ledger.Customer, name: str, raw_args: str) -> dict:
    """Run one tool call. Bad arguments come back as an error the model can read and correct."""
    try:
        a = json.loads(raw_args or "{}")
        order_id = str(a.get("order_id") or "").strip().upper()
        ids = [int(i) for i in a.get("item_ids") or []]
        reason = str(a.get("reason") or "").strip()
    except (ValueError, TypeError, AttributeError):
        return {"error": "bad_arguments", "message": "Send valid JSON arguments."}
    if name == "escalate":
        return {"status": "case_opened", "case": (await ledger.open_case(c, reason or "asked for a person", order_id))[:8]}
    if name == "get_order":
        o = await ledger.get_order(c, order_id)
        if o is None:
            return {"error": "not_found", "message": "This customer has no order with that ID."}
        late = max(0, int((o.delivered_at - o.promised_at).total_seconds() // 60)) if o.delivered_at else None
        return {"order_id": o.id, "restaurant": o.restaurant, "delivered_at": o.delivered_at.isoformat(timespec="minutes") if o.delivered_at else None,
                "minutes_late": late, "paid": rs(o.paid_paise),
                "items": [{"item_id": i.id, "name": i.name, "price": rs(i.price_paise), "refund_decided": i.id in o.refunded_items} for i in o.items],
                "already_refunded": rs(o.refunded_paise)}
    if name == "check_refund":
        q = await ledger.check(c, order_id, ids, reason.lower())
        if q is None:
            return {"error": "not_found", "message": "This customer has no order with that ID."}
        return {"allowed": q.eligible, "amount": rs(q.amount_paise), "needs_a_person": q.needs_review, "why": q.why}
    if name == "issue_refund":
        r = await ledger.issue(c, order_id, ids, reason.lower())
        return {"status": r.status, "amount": rs(r.amount_paise), "already_done_earlier": r.already, "order_id": order_id, "why": r.why}
    return {"error": "unknown_tool"}
