"""The last check before the customer reads a reply: words against the ledger."""
import pytest

from tomato.agent.reply_check import matches_ledger

PAID = [{"order_id": "TOM-1001", "status": "paid", "amount_paise": 15_000, "items": ["Biryani"]}]


@pytest.mark.parametrize("reply", [
    "Your refund for order TOM-1012 has been processed.",
    "I looked at TOM-1012. Your refund has been processed.",
    "TOM-1012 ka refund kar diya hai.",
    "Refunds for TOM-1001 and TOM-1012: both orders were refunded.",
])
def test_a_refund_on_one_order_does_not_prove_a_claim_about_another(reply):
    assert not matches_ledger(reply, PAID, [])


@pytest.mark.parametrize("reply", ["Your refund for order TOM-1001 has been processed.", "Your refund has been processed.",
                                   "I looked at TOM-1001. Your refund has been processed.", "TOM-1012 cannot be refunded.",
                                   "TOM-1001 was refunded. For TOM-1012, a refund is not possible."])
def test_true_claims_pass(reply):
    assert matches_ledger(reply, PAID, [])


@pytest.mark.parametrize("word", ["रिफ़ंड", "रिफंड", "रिफण्ड", "रिफन्ड", "रीफंड", "रि\u095eंड"])
@pytest.mark.parametrize("end", ["कर दिया गया है।", "हो गया है।", "प्रोसेस कर दिया है।"])
def test_hindi_claims_are_seen_in_every_spelling(word, end):
    reply = f"आपका {word} {end}"
    assert not matches_ledger(reply, [], []) and matches_ledger(reply, PAID, [])


def test_hindi_words_that_promise_nothing_pass():
    assert matches_ledger("आपका रिफ़ंड नहीं हो सकता।", [], []) and matches_ledger("क्या आपको रिफ़ंड चाहिए?", [], [])


def test_the_dashboard_refuses_to_start_without_a_session_secret():
    import os
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-c", "import tomato.control.auth"], env={**os.environ, "SESSION_SECRET": ""}, capture_output=True, text=True)
    assert r.returncode != 0 and "make_env.py" in r.stderr
