import pytest

from tomato.common.types import ProviderError
from tomato.gateway.providers import Gemini, Groq
from tomato.gateway.providers.base import error_from_status


def call(cid, sig=None):
    c = {"id": cid, "type": "function", "function": {"name": "f", "arguments": "{}"}}
    return {**c, "extra_content": {"google": {"thought_signature": sig}}} if sig else c


HISTORY = {"messages": [{"role": "user", "content": "x"},
                        {"role": "assistant", "content": None, "tool_calls": [call("a"), call("b", "abc")]},
                        {"role": "tool", "tool_call_id": "a", "content": "1"}], "stream": True}


def test_gemini_adds_a_signature_only_where_missing():
    out = Gemini().prepare(HISTORY, "gemini-3.5-flash-lite")
    sigs = [c["extra_content"]["google"]["thought_signature"] for c in out["messages"][1]["tool_calls"]]
    assert sigs == ["skip_thought_signature_validator", "abc"]
    assert "extra_content" not in HISTORY["messages"][1]["tool_calls"][0]      # the caller's body is not changed


def test_groq_drops_extra_content_and_uses_low_reasoning():
    out = Groq().prepare(HISTORY, "openai/gpt-oss-20b")
    assert all("extra_content" not in c for c in out["messages"][1]["tool_calls"])
    assert out["reasoning_effort"] == "low"
    assert Groq().prepare({**HISTORY, "reasoning_effort": "high"}, "openai/gpt-oss-20b")["reasoning_effort"] == "high"


def test_stream_always_requests_usage():
    for p in (Groq(), Gemini()):
        assert p.prepare(HISTORY, "m")["stream_options"] == {"include_usage": True}
        assert "stream_options" not in p.prepare({"messages": []}, "m")


@pytest.mark.parametrize("status,kind", [(500, "server"), (503, "server"), (429, "rate_limit"), (401, "auth"),
                                         (404, "auth"), (400, "bad_request"), (422, "bad_request"), (413, "bad_request")])
def test_status_mapping(status, kind):
    assert error_from_status(status, "x", {}).kind == kind


def test_error_text_never_contains_the_api_key():
    e = error_from_status(401, "bad key test-groq-secret", {})
    assert isinstance(e, ProviderError) and "test-groq-secret" not in str(e)


def test_retry_after_is_read():
    assert error_from_status(429, "x", {"retry-after": "7"}).retry_after == 7
    assert error_from_status(429, "x", {}).retry_after == 10


def test_provider_errors_are_understood_and_hide_the_account():
    from tomato.gateway.providers.base import error_from_status
    e = error_from_status(429, '{"error": {"message": "Rate limit reached for model `m` in organization `org_01abc` on RPM. Please try again in 6.2s."}}', {})
    assert (e.kind, e.retry_after) == ("rate_limit", 7) and "org_01abc" not in e.message
    e = error_from_status(429, '[{"error": {"message": "You exceeded your current quota", "details": [{"retryDelay": "34s"}]}}]', {})
    assert e.retry_after == 34
    e = error_from_status(400, '{"error": {"message": "Failed to validate JSON.", "code": "json_validate_failed"}}', {})
    assert e.kind == "bad_output"                                      # the model's mistake, not the caller's


def test_a_bad_tool_call_written_by_the_model_is_not_the_callers_fault():
    from tomato.gateway.providers.base import error_from_status
    assert error_from_status(400, '{"error": {"message": "Failed to call a function", "code": "tool_use_failed"}}', {}).kind == "bad_output"
