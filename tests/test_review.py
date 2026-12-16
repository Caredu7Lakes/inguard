import json

import pytest

from inguard.review import review_diff

ENV = {
    "INGUARD_LLM_BASE_URL": "https://api.example.com/v1/",
    "INGUARD_LLM_API_KEY": "k-123",
    "INGUARD_LLM_MODEL": "model-x",
}


def fake_post(captured):
    def post(url, headers, body):
        captured.update(url=url, headers=headers, body=json.loads(body))
        return {"choices": [{"message": {"content": "Sem riscos."}}]}

    return post


def test_disabled_without_settings():
    assert "AI review disabled" in review_diff("diff", "lint", environ={})


def test_bearer_auth_and_payload():
    captured = {}
    out = review_diff("+DROP TABLE x;", "lint-md", environ=ENV, post=fake_post(captured))
    assert out.endswith("Sem riscos.")
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer k-123"
    assert captured["body"]["model"] == "model-x"
    assert "DROP TABLE" in captured["body"]["messages"][1]["content"]


def test_azure_api_key_header():
    captured = {}
    review_diff("+x", "", environ={**ENV, "INGUARD_LLM_AUTH": "api-key"}, post=fake_post(captured))
    assert captured["headers"]["api-key"] == "k-123"
    assert "Authorization" not in captured["headers"]


def test_truncates_large_diff():
    captured = {}
    review_diff("a" * 50, "", max_chars=10, environ=ENV, post=fake_post(captured))
    assert "[diff truncated]" in captured["body"]["messages"][1]["content"]


def test_empty_diff_skips_call():
    assert "No migrations changed" in review_diff("  ", "", environ=ENV, post=lambda *a: pytest.fail())


def test_unexpected_response():
    with pytest.raises(RuntimeError, match="unexpected response"):
        review_diff("+x", "", environ=ENV, post=lambda *a: {"error": "x"})
