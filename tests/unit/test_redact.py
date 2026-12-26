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


def test_no_part_of_a_message_can_carry_personal_data_past_us():
    raw = '{"9812345673": {"ok": 1}, "asha@example.com": 2}'
    tool = {"type": "function", "function": {"name": "find", "description": "d", "parameters": {"type": "object", "properties": {
        "name": {"type": "string", "description": "like 9812345674"}, "type": {"enum": ["9812345675"]}}}}}
    body, _ = redact_body({"messages": [
        {"role": "user", "content": "x", "phone": "9812345676", "reasoning_content": "9812345677"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "note": "9812345678", "function": {
            "name": "find", "arguments": raw, "extra": "9812345679"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": raw}], "tools": [tool], "metadata": {"name": "9812345680"}})
    out = json.dumps(body)
    assert "98123456" not in out and "asha@example.com" not in out
    assert body["tools"][0]["function"]["name"] == "find" and body["messages"][1]["tool_calls"][0]["id"] == "c1"
    assert body["messages"][2]["tool_call_id"] == "c1"


def test_the_signature_on_a_gemini_tool_call_survives():
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}, "extra_content": {"google": {"thought_signature": "Abc9812345670=="}}}
    body, _ = redact_body({"messages": [{"role": "assistant", "content": None, "tool_calls": [call, {**call, "extra_content": None}]}]})
    assert body["messages"][0]["tool_calls"][0] == call and "extra_content" not in body["messages"][0]["tool_calls"][1]


@pytest.mark.parametrize("s", ["98765\u201143210", "98765\u201343210", "98765\u221243210", "98765,43210", "00919876543210", "0091 98765 43210"])
def test_more_ways_to_write_a_phone_number(s):
    st = RedactionState()
    assert redact_text(f"call {s} now", st) == "call [PHONE_1] now"


@pytest.mark.parametrize("s", ["total 65,000 and 72,000", "12345,67890", "\u20b998,76,543", "ids 61234,56789,12345"])
def test_ordinary_numbers_with_commas_are_left_alone(s):
    assert redact_text(s, RedactionState()) == s
