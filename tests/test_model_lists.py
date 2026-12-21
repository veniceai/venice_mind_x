"""The two model lists: the public catalog (no key) for anything a prompt sees, the
bot key's catalog only for checking the configured models (offline; HTTP is stubbed)."""
import pytest

import venice_api
import venice_knowledge as vk
from config import Config
from scripts.fetch_venice_data import _add_configured, _slim_model


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": self._data}


@pytest.fixture
def fresh_caches(monkeypatch):
    monkeypatch.setattr(vk, "_models_cache", {"data": None, "ts": 0.0})
    monkeypatch.setattr(vk, "_account_models_cache", {"data": None, "ts": 0.0})


def _serve(monkeypatch, data):
    seen = []

    def get(url, headers=None, timeout=None):
        seen.append(headers)
        return _Resp(data)
    monkeypatch.setattr(vk.requests, "get", get)
    return seen


def test_public_list_is_fetched_without_the_key(monkeypatch, fresh_caches):
    seen = _serve(monkeypatch, [{"id": "public-model"}])
    assert [m["id"] for m in vk.get_models()] == ["public-model"]
    assert seen == [{}]


def test_account_list_is_fetched_with_the_key(monkeypatch, fresh_caches):
    seen = _serve(monkeypatch, [{"id": "beta-model"}])
    assert [m["id"] for m in vk.get_account_models()] == ["beta-model"]
    assert seen == [{"Authorization": f"Bearer {Config.VENICE_API_KEY}"}]


def test_snapshot_fallback_keeps_account_only_models_out_of_the_public_list(monkeypatch, fresh_caches):
    def offline(*a, **k):
        raise ConnectionError("offline")
    monkeypatch.setattr(vk.requests, "get", offline)
    monkeypatch.setattr(vk, "_load_models_snapshot",
                        lambda: [{"id": "public-model"}, {"id": "beta-model", "account_only": True}])
    assert [m["id"] for m in vk.get_models()] == ["public-model"]
    assert [m["id"] for m in vk.get_account_models()] == ["public-model", "beta-model"]


def test_validation_checks_the_models_the_key_can_call(monkeypatch):
    monkeypatch.setattr(vk, "get_models", lambda: [])
    monkeypatch.setattr(vk, "get_account_models",
                        lambda: [{"id": mid} for mid in Config.configured_models().values()])
    assert vk.validate_configured_models() == {}


def test_capability_lookup_uses_the_account_list(monkeypatch):
    monkeypatch.setattr(venice_api, "get_models", lambda: [])
    monkeypatch.setattr(venice_api, "get_account_models", lambda: [
        {"id": "beta-model", "model_spec": {"capabilities": {"supportsReasoningEffort": True}}},
    ])
    assert venice_api._supports("beta-model", "supportsReasoningEffort", False) is True


def test_snapshot_adds_only_configured_models_missing_from_the_public_catalog():
    public = {"object": "list", "data": [{"id": "a"}, {"id": "b"}]}
    account = {"data": [{"id": "a"}, {"id": "b"}, {"id": "beta-model"}, {"id": "unreleased-model"}]}
    payload, added, unknown = _add_configured(public, account, {"a", "beta-model", "retired-model"})
    assert [m["id"] for m in payload["data"]] == ["a", "b", "beta-model"]
    assert payload["data"][-1]["account_only"] is True
    assert added == {"beta-model"} and unknown == {"retired-model"}
    assert len(public["data"]) == 2


def test_slim_model_keeps_the_account_only_mark():
    assert _slim_model({"id": "beta-model", "account_only": True})["account_only"] is True
    assert "account_only" not in _slim_model({"id": "a"})


def test_committed_snapshot_marks_only_configured_models_account_only():
    marked = {m["id"] for m in vk._load_models_snapshot() if m.get("account_only")}
    assert marked <= set(Config.configured_models().values())
