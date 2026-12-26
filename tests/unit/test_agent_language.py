import pytest

from tomato.agent.loop import language


@pytest.mark.parametrize("text,want", [
    ("मेरा ऑर्डर देर से आया", "Hindi"), ("My order मेरा late था", "Hindi"),
    ("Order TOM-1 ka paneer tikka kharab nikla, refund do", "Hinglish"), ("biryani thandi thi yaar", "Hinglish"), ("paise wapas karo", "Hinglish"),
    ("My biryani was cold. Please do refund it to me.", "English"), ("I was at the main gate, where is my thali?", "English"), ("refund", "English"), ("??", "English")])
def test_language_of_the_customer(text, want):
    assert language(text) == want
