"""Batch semantic scoring parsing regressions."""

from core.llm_client import LLMClient, new_llm_client


def _client(monkeypatch, reply):
    client = LLMClient({"provider": "openai_compatible", "model": "test"})
    client._available = True
    calls = []
    replies = [reply] if isinstance(reply, str) else list(reply)

    def fake_chat(prompt, **_kwargs):
        calls.append(prompt)
        return replies[min(len(calls) - 1, len(replies) - 1)]

    monkeypatch.setattr(client, "chat", fake_chat)
    return client, calls


def _items():
    return [
        {"content": "release 1.3.0 notes"},
        {"content": "FTS5 retrieval"},
        {"content": "port 8005 health check"},
    ]


def test_batch_scores_use_labels_not_prompt_indexes(monkeypatch):
    client, _ = _client(monkeypatch, "[0] 7\n[1] 3\n[2] 9")
    assert client._batch_score_inner("query", _items()) == [0.7, 0.3, 0.9]


def test_batch_scores_accept_plain_space_separated_reply(monkeypatch):
    client, _ = _client(monkeypatch, "7 3 9")
    assert client._batch_score_inner("query", _items()) == [0.7, 0.3, 0.9]


def test_batch_score_mismatch_falls_back_per_item(monkeypatch):
    client, calls = _client(monkeypatch, ["[0] 7\n[1] 3", "7", "3", "9"])
    # The first call is the batch; the next three are per-item fallbacks.
    assert client._batch_score_inner("query", _items()) == [0.7, 0.3, 0.9]
    assert len(calls) == 4


def test_resolve_api_key_expands_env_reference(monkeypatch):
    monkeypatch.setenv("ECHOMIND_TEST_LLM_KEY", "secret-value")
    assert LLMClient._resolve_api_key(
        {"api_key": "${ECHOMIND_TEST_LLM_KEY}"}) == "secret-value"
    assert LLMClient._resolve_api_key({"api_key": "literal"}) == "literal"
    assert LLMClient._resolve_api_key({"api_key": None}) == ""


def test_resolve_api_key_missing_env_reference_does_not_raise(monkeypatch):
    monkeypatch.delenv("ECHOMIND_TEST_MISSING_KEY", raising=False)
    assert LLMClient._resolve_api_key(
        {"api_key": "${ECHOMIND_TEST_MISSING_KEY}"}) == ""
    client = new_llm_client({
        "provider": "openai_compatible",
        "endpoint": "http://llm.example/v1",
        "api_key": "${ECHOMIND_TEST_MISSING_KEY}",
        "model": "m",
    })
    assert client is not None
    assert client._api_key == ""
