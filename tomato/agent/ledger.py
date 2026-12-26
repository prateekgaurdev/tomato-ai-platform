"""Orders, refunds and the agent's saved steps. This is where money is protected.

A refund happens at most once because the database refuses a second row for the same item
(primary key on refund_items) or a second late refund for the same order (partial unique index).
"""
import datetime as dt
from dataclasses import dataclass, field

from ..common import db
from .policy import Item, Order, Quote, quote

NAMES = ["Asha", "Kabir", "Meera", "Rohan", "Zoya", "Ishaan", "Tara", "Dev"]
HOUR = dt.timedelta(hours=1)
# story, restaurant, hours since delivery, minutes late, items (name, rupees), other charges
STORIES = [
    ("cold", "Hyderabad House", 1, 5, [("Chicken Biryani", 320), ("Raita", 60)], 40),
    ("late", "Udupi Corner", 2, 55, [("Masala Dosa", 180), ("Filter Coffee", 90)], 30),
    ("big", "Punjab Rasoi", 1, 10, [("Party Thali for 4", 1240), ("Gulab Jamun", 160)], 0),
    ("old", "Tikka Town", 72, 0, [("Paneer Tikka", 290)], 20),
]


@dataclass(frozen=True)
class Customer:
    id: str
    name: str
    session_id: str


@dataclass(frozen=True)
class Refund:
    status: str                      # paid | pending_review | rejected | refused
    amount_paise: int = 0
    id: str | None = None
    already: bool = False            # an earlier claim made this refund; nothing new was paid
    why: str = ""
    item_ids: list[int] = field(default_factory=list)


async def new_customer(session_id: str) -> Customer:
    """A private customer with fresh orders, so one visitor cannot use up another's demo."""
    now = dt.datetime.now(dt.timezone.utc)
    name = NAMES[sum(session_id.encode()) % len(NAMES)]
    p = await db.pool()
    async with p.acquire() as c, c.transaction():
        cid = await c.fetchval("insert into shop.customers (session_id, name) values ($1,$2) returning id", session_id, name)
        for story, place, ago, late, items, extra in STORIES:
            delivered = now - ago * HOUR
            oid = await c.fetchval(
                """insert into shop.orders (customer_id, restaurant, scenario, placed_at, promised_at, delivered_at, paid_paise)
                   values ($1,$2,$3,$4,$5,$6,$7) returning id""", cid, place, story, delivered - HOUR - dt.timedelta(minutes=late),
                delivered - dt.timedelta(minutes=late), delivered, (sum(r for _, r in items) + extra) * 100)
            await c.executemany("insert into shop.order_items (order_id, line, name, price_paise) values ($1,$2,$3,$4)",
                                [(oid, i, n, r * 100) for i, (n, r) in enumerate(items, 1)])
    return Customer(str(cid), name, session_id)


async def customer(session_id: str) -> Customer | None:
    r = await (await db.pool()).fetchrow("select id, name from shop.customers where session_id=$1 and expires_at > now()", session_id)
    return Customer(str(r["id"]), r["name"], session_id) if r else None


_ORDERS = """
select o.*, (select jsonb_agg(jsonb_build_array(i.line, i.name, i.price_paise) order by i.line) from shop.order_items i where i.order_id=o.id) items,
  (select coalesce(sum(r.amount_paise),0)::bigint from shop.refunds r where r.order_id=o.id and r.status <> 'rejected') refunded,
  (select coalesce(array_agg(x.line), '{}') from shop.refund_items x where x.order_id=o.id) lines,
  exists(select 1 from shop.refunds r where r.order_id=o.id and r.reason='late') late
from shop.orders o where o.customer_id=$1::uuid"""


def _order(r) -> Order:
    return Order(r["id"], [Item(*i) for i in r["items"]], r["paid_paise"], r["promised_at"], r["delivered_at"], r["refunded"],
                 frozenset(r["lines"]), r["late"], r["restaurant"], r["scenario"])


async def orders(c: Customer) -> list[Order]:
    return [_order(r) for r in await (await db.pool()).fetch(_ORDERS + " order by o.id", c.id)]


async def get_order(c: Customer, order_id: str) -> Order | None:
    """None for an unknown order and for someone else's order alike, so nothing can be probed."""
    r = await (await db.pool()).fetchrow(_ORDERS + " and o.id=$2", c.id, order_id)
    return _order(r) if r else None


async def _claims(conn, c: Customer) -> int:
    return await conn.fetchval("select count(*) from shop.refunds where customer_id=$1::uuid and created_at > now() - interval '30 days'", c.id)


async def check(c: Customer, order_id: str, item_ids: list[int], reason: str) -> Quote | None:
    o = await get_order(c, order_id)
    return quote(o, item_ids, reason, await _claims(await db.pool(), c), dt.datetime.now(dt.timezone.utc)) if o else None


async def issue(c: Customer, order_id: str, item_ids: list[int], reason: str) -> Refund:
    """Pay a refund, send it to a person, or say why not. Safe to call any number of times."""
    p = await db.pool()
    async with p.acquire() as conn, conn.transaction():
        # One claim at a time per customer: the order total and the 30-day count cannot change under us.
        await conn.fetchval("select 1 from shop.customers where id=$1::uuid for update", c.id)
        row = await conn.fetchrow(_ORDERS + " and o.id=$2", c.id, order_id)
        if row is None:
            return Refund("refused", why="No such order for this customer.")
        o = _order(row)
        q = quote(o, item_ids, reason, await _claims(conn, c), dt.datetime.now(dt.timezone.utc))
        if not q.eligible:
            old = await _existing(conn, o, item_ids, reason)
            return old or Refund("refused", why=q.why)
        status = "pending_review" if q.needs_review else "paid"
        rid = await conn.fetchval(
            "insert into shop.refunds (order_id, customer_id, reason, amount_paise, status, why) values ($1,$2::uuid,$3,$4,$5,$6) returning id",
            order_id, c.id, reason, q.amount_paise, status, q.why)
        await conn.executemany("insert into shop.refund_items (order_id, line, refund_id, amount_paise) values ($1,$2,$3,$4)",
                               [(order_id, line, rid, paise) for line, paise in q.shares.items()])
        return Refund(status, q.amount_paise, str(rid), False, q.why, q.item_ids)


async def _existing(conn, o: Order, item_ids: list[int], reason: str) -> Refund | None:
    if reason == "late":
        r = await conn.fetchrow("select * from shop.refunds where order_id=$1 and reason='late'", o.id)
    else:
        r = await conn.fetchrow("""select r.* from shop.refunds r join shop.refund_items i on i.refund_id = r.id
                                   where i.order_id=$1 and i.line = any($2::int[]) order by r.created_at limit 1""", o.id, item_ids)
    if r is None:
        return None
    lines = [x["line"] for x in await conn.fetch("select line from shop.refund_items where refund_id=$1", r["id"])]
    return Refund(r["status"], r["amount_paise"], str(r["id"]), True, "This was already decided earlier. " + r["why"], lines)


async def refunds(c: Customer) -> list[dict]:
    rows = await (await db.pool()).fetch(
        """select r.id::text, r.order_id, r.reason, r.amount_paise, r.status, r.why, r.created_at,
                  (select coalesce(array_agg(oi.name order by oi.line), '{}') from shop.refund_items i
                   join shop.order_items oi using (order_id, line) where i.refund_id = r.id) items
           from shop.refunds r where r.customer_id=$1::uuid order by r.created_at""", c.id)
    return [{**dict(r), "created_at": r["created_at"].isoformat()} for r in rows]


async def review(refund_id: str, approve: bool, actor: str) -> bool:
    """A person's decision on a waiting refund. False if someone has already decided."""
    return bool(await (await db.pool()).fetchval(
        """update shop.refunds set status=$2, reviewed_by=$3, reviewed_at=now() where id=$1::uuid and status='pending_review' returning 1""",
        refund_id, "paid" if approve else "rejected", actor))


async def open_case(c: Customer, reason: str, order_id: str | None = None) -> str:
    known = order_id if order_id and await get_order(c, order_id) else None
    return str(await (await db.pool()).fetchval(
        "insert into shop.cases (customer_id, order_id, reason) values ($1::uuid,$2,$3) returning id", c.id, known, reason[:500]))


async def steps(session_id: str) -> list[dict]:
    return [dict(r) for r in await (await db.pool()).fetch(
        "select seq, message, trace_id, meta from shop.agent_steps where session_id=$1 order by seq", session_id)]


async def save_step(session_id: str, kind: str, message: dict, trace_id: str | None = None, **meta) -> None:
    """Written before the next step starts, so a crash loses nothing that already happened."""
    await (await db.pool()).execute(
        """insert into shop.agent_steps (session_id, seq, message, trace_id, meta)
           select $1::text, coalesce(max(seq), 0) + 1, $2, $3, $4 from shop.agent_steps where session_id=$1::text""",
        session_id, message, trace_id, {"kind": kind, **meta})
