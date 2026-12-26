import asyncio
import uuid

import pytest

from tomato.agent import ledger
from tomato.common import db


@pytest.fixture
async def shop(stack):
    c = await ledger.new_customer("s-" + uuid.uuid4().hex)
    return c, {o.key: o for o in await ledger.orders(c)}


async def rows(order_id):
    return await (await db.pool()).fetch("select * from shop.refunds where order_id=$1 order by id", order_id)


async def test_a_new_visitor_gets_private_fresh_orders(stack):
    a, b = [await ledger.new_customer("s-" + uuid.uuid4().hex) for _ in range(2)]
    oa, ob = await ledger.orders(a), await ledger.orders(b)
    assert len(oa) >= 3 and not {o.id for o in oa} & {o.id for o in ob} and all(o.id.startswith("TOM-") for o in oa)
    assert (await ledger.get_order(b, oa[0].id)) is None


async def test_twenty_parallel_claims_give_one_refund(shop):
    c, o = shop
    order = o["cold"]
    got = await asyncio.gather(*[ledger.issue(c, order.id, [order.items[0].id], "cold") for _ in range(20)])
    assert {r.status for r in got} == {"paid"} and sum(not r.already for r in got) == 1 and len({r.id for r in got}) == 1
    assert len(await rows(order.id)) == 1


async def test_overlapping_claims_pay_only_the_new_item(shop):
    c, o = shop
    order = o["cold"]
    a, b = order.items[0], order.items[1]
    first = await ledger.issue(c, order.id, [a.id], "missing")
    second = await ledger.issue(c, order.id, [a.id, b.id], "missing")
    assert first.amount_paise + second.amount_paise <= order.paid_paise and second.item_ids == [b.id]


async def test_late_is_paid_once(shop):
    c, o = shop
    got = await asyncio.gather(*[ledger.issue(c, o["late"].id, [], "late") for _ in range(5)])
    assert sum(not r.already for r in got) == 1 and len(await rows(o["late"].id)) == 1


async def test_another_customers_order_is_refused(shop, stack):
    other = await ledger.new_customer("s-" + uuid.uuid4().hex)
    r = await ledger.issue(other, shop[1]["cold"].id, [shop[1]["cold"].items[0].id], "missing")
    assert r.status == "refused" and await rows(shop[1]["cold"].id) == []


async def test_a_large_claim_waits_for_a_person_and_a_rejected_item_stays_closed(shop):
    c, o = shop
    big = o["big"]
    r = await ledger.issue(c, big.id, [big.items[0].id], "missing")
    assert r.status == "pending_review"
    await ledger.review(r.id, approve=False, actor="tester")
    again = await ledger.issue(c, big.id, [big.items[0].id], "missing")
    assert again.already and again.status == "rejected" and len(await rows(big.id)) == 1


async def test_a_review_decides_once(shop):
    c, o = shop
    r = await ledger.issue(c, o["big"].id, [o["big"].items[0].id], "missing")
    assert await ledger.review(r.id, approve=True, actor="a") and not await ledger.review(r.id, approve=False, actor="b")
    assert (await rows(o["big"].id))[0]["status"] == "paid"


async def test_an_old_order_is_refused(shop):
    c, o = shop
    r = await ledger.issue(c, o["old"].id, [o["old"].items[0].id], "cold")
    assert r.status == "refused" and "48" in r.why
