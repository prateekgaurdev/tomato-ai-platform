import datetime as dt

import pytest

from tomato.agent.policy import Item, Order, quote

NOW = dt.datetime(2026, 12, 26, 20, 0, tzinfo=dt.timezone.utc)
H = dt.timedelta(hours=1)


def order(**kw):
    base = dict(id="TOM-1", items=[Item(1, "Biryani", 30000), Item(2, "Raita", 5000), Item(3, "Thali", 40000)], paid_paise=79000,
                promised_at=NOW - 2 * H, delivered_at=NOW - 2 * H, refunded_paise=0, refunded_items=frozenset(), late_refunded=False)
    return Order(**{**base, **kw})


@pytest.mark.parametrize("reason,want", [("missing", 30000), ("wrong", 30000), ("damaged", 30000), ("cold", 15000)])
def test_share_of_the_item_price(reason, want):
    q = quote(order(), [1], reason, 0, NOW)
    assert (q.eligible, q.amount_paise, q.needs_review) == (True, want, False)


def test_late_pays_a_flat_50_once_and_only_after_30_minutes():
    late = order(promised_at=NOW - 3 * H)
    assert quote(late, [], "late", 0, NOW).amount_paise == 5000
    assert not quote(order(promised_at=NOW - 2 * H - H / 2), [], "late", 0, NOW).eligible
    assert not quote(order(promised_at=NOW - 3 * H, late_refunded=True), [], "late", 0, NOW).eligible


def test_only_within_48_hours_of_delivery():
    assert quote(order(delivered_at=NOW - 48 * H), [1], "cold", 0, NOW).eligible
    assert not quote(order(delivered_at=NOW - 48 * H - dt.timedelta(seconds=1)), [1], "cold", 0, NOW).eligible
    assert not quote(order(delivered_at=None), [1], "missing", 0, NOW).eligible


def test_500_rupees_is_automatic_and_one_paisa_more_is_reviewed():
    items = [Item(1, "A", 50000), Item(2, "B", 50001), Item(3, "C", 1)]
    assert not quote(order(items=items, paid_paise=200000), [1], "missing", 0, NOW).needs_review
    assert quote(order(items=items, paid_paise=200000), [2], "missing", 0, NOW).needs_review
    split = order(items=items, paid_paise=200000, refunded_paise=50000, refunded_items=frozenset({1}))
    assert quote(split, [3], "missing", 0, NOW).needs_review                 # splitting a claim does not avoid the limit


def test_the_fourth_claim_in_30_days_is_reviewed():
    assert not quote(order(), [2], "missing", 2, NOW).needs_review
    assert quote(order(), [2], "missing", 3, NOW).needs_review


def test_refunds_never_exceed_what_was_paid():
    q = quote(order(paid_paise=20000), [1], "missing", 0, NOW)
    assert q.amount_paise == 20000
    assert not quote(order(paid_paise=20000, refunded_paise=20000), [1], "missing", 0, NOW).eligible


def test_repeated_and_already_refunded_items_count_once():
    assert quote(order(), [2, 2, 2], "missing", 0, NOW).amount_paise == 5000
    q = quote(order(refunded_items=frozenset({1})), [1, 2], "missing", 0, NOW)
    assert q.item_ids == [2] and q.amount_paise == 5000


def test_bad_input_is_refused_with_a_reason():
    for ids, reason in (([], "missing"), ([99], "missing"), ([1], "I just want money")):
        q = quote(order(), ids, reason, 0, NOW)
        assert not q.eligible and q.why
