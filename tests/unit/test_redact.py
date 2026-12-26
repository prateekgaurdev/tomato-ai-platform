import json
import pathlib
import time

import pytest

from tomato.common.errors import ApiError
from tomato.gateway.redact import RedactionState, redact_body, redact_text

CASES = [json.loads(x) for x in (pathlib.Path(__file__).parents[1] / "fixtures/pii_cases.jsonl").read_text(encoding="utf8").splitlines()]


@pytest.mark.parametrize("c", CASES, ids=lambda c: c["s"][:30].encode("ascii", "replace").decode())
def test_labelled_cases(c):
    st = RedactionState()
    out = redact_text(c["s"], st)
    assert sorted(st.counts) == sorted(c["t"]), out
    if not c["t"]:
        assert out == c["s"]


@pytest.mark.parametrize("s,out", [
    ("मेरा नंबर ९८७६५४३२१० है", "मेरा नंबर [PHONE_1] है"),
    ("a@b.co and A@b.co and c@d.in", "[EMAIL_1] and [EMAIL_1] and [EMAIL_2]"),
    ("9876543210 or +91 98765 43210", "[PHONE_1] or [PHONE_1]"),
    ("mera number nau aath saat chhe paanch chaar teen do ek shunya hai", "mera number [PHONE_1] hai"),
])
def test_exact_replacement(s, out):
    assert redact_text(s, RedactionState()) == out


def test_every_text_field_of_a_request_is_covered_but_ids_are_not_changed():
    body = {"user": "9876543210", "messages": [
        {"role": "system", "content": "help a@b.co"},
        {"role": "user", "content": [{"type": "text", "text": "call 9876543210"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_9876543210", "type": "function", "function": {"name": "f", "arguments": "{\"phone\": \"9876543210\"}"}}]},
        {"role": "tool", "tool_call_id": "call_9876543210", "content": "{\"phone\": 9876543210}"}]}
    out, st = redact_body(body)
    dump = json.dumps(out["messages"])
    assert dump.count("9876543210") == 2 and out["user"] == "[PHONE_1]"            # only the two ids are left
    json.loads(out["messages"][2]["tool_calls"][0]["function"]["arguments"])
    assert body["messages"][1]["content"][0]["text"] == "call 9876543210" and st.counts == {"PHONE": 4, "EMAIL": 1}


def test_images_are_refused_because_we_cannot_redact_them():
    with pytest.raises(ApiError) as e:
        redact_body({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]})
    assert e.value.code == "unsupported_content" and e.value.status == 400


def test_time_grows_with_the_text_and_not_with_its_square():
    st, t = RedactionState(), time.perf_counter()
    out = redact_text("call 9812345670 or a@b.com. " * 30_000, st)
    assert st.counts == {"PHONE": 30_000, "EMAIL": 30_000} and out.startswith("call [PHONE_1] or [EMAIL_1].")
    assert time.perf_counter() - t < 5
