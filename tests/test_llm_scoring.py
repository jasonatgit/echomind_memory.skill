"""Batch semantic scoring parsing regressions."""

from core.llm_client import LLMClient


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
