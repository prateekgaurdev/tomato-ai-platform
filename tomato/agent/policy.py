"""The refund rules. Plain functions over plain data: no model, no database, no clock of their own."""
import datetime as dt
from dataclasses import dataclass, field

SHARE = {"missing": 100, "wrong": 100, "damaged": 100, "cold": 50}     # percent of the item price
LATE_PAISE, LATE_AFTER = 5_000, dt.timedelta(minutes=30)
CLAIM_WINDOW = dt.timedelta(hours=48)
AUTO_LIMIT_PAISE = 50_000                                              # above ₹500 per order, a person decides
AUTO_CLAIMS_30D = 3
REASONS = (*SHARE, "late")


@dataclass(frozen=True)
class Item:
    id: int                        # line number within its order
    name: str
    price_paise: int


@dataclass(frozen=True)
class Order:
    id: str
    items: list[Item]
    paid_paise: int
    promised_at: dt.datetime
    delivered_at: dt.datetime | None
    refunded_paise: int = 0        # paid and waiting refunds together
    refunded_items: frozenset = frozenset()
    late_refunded: bool = False
    restaurant: str = ""
    key: str = ""


@dataclass(frozen=True)
class Quote:
    eligible: bool
    why: str
    amount_paise: int = 0
    needs_review: bool = False
    item_ids: list[int] = field(default_factory=list)
    shares: dict[int, int] = field(default_factory=dict)      # line -> paise


def quote(order: Order, item_ids: list[int], reason: str, claims_30d: int, now: dt.datetime) -> Quote:
    """What the policy allows for this claim. The amount always comes from here."""
    if reason not in REASONS:
        return Quote(False, f"The reason must be one of: {', '.join(REASONS)}.")
    if order.delivered_at is None:
        return Quote(False, "This order has not been delivered yet.")
    if now - order.delivered_at > CLAIM_WINDOW:
        return Quote(False, "Refunds are possible within 48 hours of delivery, and this order is older.")
    left = order.paid_paise - order.refunded_paise
    if left <= 0:
        return Quote(False, "Everything paid for this order has already been refunded.")

    shares: dict[int, int] = {}
    if reason == "late":
        late_by = order.delivered_at - order.promised_at
        if order.late_refunded:
            return Quote(False, "The late-delivery refund for this order was already given.")
        if late_by <= LATE_AFTER:
            return Quote(False, f"This order was {max(0, int(late_by.total_seconds() // 60))} minutes late. "
                                "The late refund starts after 30 minutes.")
        amount, why = min(LATE_PAISE, left), "Late by more than 30 minutes: a fixed ₹50."
    else:
        by_id = {i.id: i for i in order.items}
        wanted = [i for i in dict.fromkeys(item_ids) if i in by_id]
        if not wanted:
            return Quote(False, "Name at least one item from this order.")
        fresh = [i for i in wanted if i not in order.refunded_items]
        if not fresh:
            return Quote(False, "These items already have a refund decision.")
        for i in fresh:
            shares[i] = min(by_id[i].price_paise * SHARE[reason] // 100, left - sum(shares.values()))
        amount, why = sum(shares.values()), f"{reason.capitalize()} items are refunded at {SHARE[reason]}% of their price."

    review = order.refunded_paise + amount > AUTO_LIMIT_PAISE or claims_30d >= AUTO_CLAIMS_30D
    if review:
        why += " A person has to approve this one."
    return Quote(True, why, amount, review, list(shares), shares)
