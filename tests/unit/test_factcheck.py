import json
import pathlib

import pytest

from tomato.gateway.factcheck import conflict, facts

PAIRS = [json.loads(x) for x in (pathlib.Path(__file__).parents[1] / "fixtures/near_miss.jsonl").read_text(encoding="utf8").splitlines()]


@pytest.mark.parametrize("a,b,why", [
    ("refund for ₹500", "refund for ₹5,000", "numbers"),
    ("offer on 25 December", "offer on 26 December", "numbers"),
    ("refund the order", "do not refund the order", "negation"),
    ("refund karo", "refund mat karo", "negation"),
    ("रिफंड करो", "रिफंड नहीं करो", "negation"),
    ("enable alerts", "disable alerts", "opposites"),
    ("open on Monday", "open on Sunday", "opposites"),
    ("two pizzas", "three pizzas", "numbers"),
    ("Convert 10 USD to INR", "Convert 10 INR to USD", "order"),
])
def test_a_changed_fact_is_a_conflict(a, b, why):
    assert conflict(facts(a), facts(b)) == why and conflict(facts(b), facts(a)) == why


@pytest.mark.parametrize("a,b", [("pay ₹1,250.50", "₹1250.50 payment"), ("दो पिज़्ज़ा", "2 pizza"), ("don't refund", "do not refund"),
                                 ("What is 24x7 support?", "Explain 24x7 support")])
def test_the_same_fact_in_other_words_is_not(a, b):
    assert conflict(facts(a), facts(b)) is None


def test_every_true_rewording_survives_the_fact_check():
    assert [p for p in PAIRS if p["same"] and conflict(facts(p["a"]), facts(p["b"]))] == []


def test_the_fact_check_alone_rejects_at_least_half_of_the_near_misses():
    bad = [p for p in PAIRS if not p["same"]]
    assert sum(bool(conflict(facts(p["a"]), facts(p["b"]))) for p in bad) >= len(bad) // 2
