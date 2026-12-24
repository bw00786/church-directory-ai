"""Test FastAPI endpoints."""

import pytest
from unittest.mock import AsyncMock, Mock
from fastapi.testclient import TestClient

from app.agents import llm as llm_module
from app.config import settings
from app.main import app

client = TestClient(app)


def test_health():
    """Test health endpoint."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_health_ready(monkeypatch):
    """Readiness aggregates component health without inference."""
    from app.health import registry

    probe = AsyncMock(side_effect=AssertionError("readiness must not probe Ollama"))
    builder = Mock(side_effect=AssertionError("readiness must not build a model"))
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)
    monkeypatch.setattr(llm_module, "build_llm", builder)
    # No Postgres in unit tests: make the database probe deterministic and fast.
    monkeypatch.setitem(registry.PROBES, "database", lambda: registry._component("off", "not configured"))
    response = client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"ready", "degraded", "not_ready"}
    assert body["checks"] == {"api": "ok"}
    assert set(body["components"]) == set(registry.PROBES)
    for component in body["components"].values():
        assert component["status"] in {"ok", "degraded", "down", "off", "mock"}
    probe.assert_not_awaited()
    builder.assert_not_called()


@pytest.mark.parametrize("ok", [True, False])
def test_health_ollama_returns_mocked_probe(monkeypatch, ok):
    result = {"ok": ok, "provider": "ollama", "model": "qwen3.8:latest"}
    result.update({"reply": "pong", "capabilities": ["tools", "vision"]} if ok else {"error": "Ollama check failed (ConnectError); check server, model tag and timeout"})
    probe = AsyncMock(return_value=result)
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)
    response = client.get("/health/ollama")
    assert response.status_code == 200
    assert response.json() == result
    probe.assert_awaited_once_with()


_OLLAMA_CHECK = {
    "ok": True,
    "provider": "ollama",
    "model": "qwen3.8:latest",
    "base_url": "http://192.0.2.44:11434",
    "capabilities": ["tools"],
    "reply": "pong",
    "discovery": {"active": "http://192.0.2.44:11434", "candidates": ["studio-mac.local"]},
}


def _keys_required(monkeypatch):
    import app.main as main_module

    for name, value in {
        "api_auth_enabled": True,
        "api_allow_unauthenticated_reads": False,
        "api_key": "operator-key-0123456789abcdef",
        "api_admin_key": "admin-key-0123456789abcdef",
    }.items():
        monkeypatch.setitem(settings.__dict__, name, value)
    monkeypatch.setattr(main_module, "_anonymous_ollama", {"at": None, "result": None})


def test_health_ollama_without_a_key_gives_the_verdict_and_not_where_the_server_is(monkeypatch):
    _keys_required(monkeypatch)
    probe = AsyncMock(return_value=dict(_OLLAMA_CHECK))
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)

    answers = [client.get("/health/ollama") for _ in range(25)]

    assert {answer.status_code for answer in answers} == {200}
    assert answers[0].json() == {"ok": True, "provider": "ollama", "capabilities": ["tools"], "reply": "pong"}
    assert all("192.0.2.44" not in answer.text and "studio-mac" not in answer.text for answer in answers)
    assert probe.await_count == 1, "a caller without a key cannot make the model run on every request"


def test_health_ollama_with_a_key_is_the_full_check_every_time(monkeypatch):
    _keys_required(monkeypatch)
    probe = AsyncMock(return_value=dict(_OLLAMA_CHECK))
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)
    headers = {"X-API-Key": "operator-key-0123456789abcdef"}

    first = client.get("/health/ollama", headers=headers)
    second = client.get("/health/ollama", headers=headers)
    wrong = client.get("/health/ollama", headers={"X-API-Key": "not-a-key"})

    assert first.json() == _OLLAMA_CHECK and second.json() == _OLLAMA_CHECK
    assert "base_url" not in wrong.json() and wrong.json()["ok"] is True
    assert probe.await_count == 3


def test_health_ollama_failure_without_a_key_names_the_kind_of_error_only(monkeypatch):
    _keys_required(monkeypatch)
    failed = {
        "ok": False,
        "provider": "ollama",
        "model": "qwen3.8:latest",
        "base_url": "http://192.0.2.44:11434",
        "discovery": {"active": None},
        "error": "Ollama check failed (ConnectError); check server, model tag and timeout",
    }
    monkeypatch.setattr(llm_module, "check_ollama_connection", AsyncMock(return_value=failed))

    body = client.get("/health/ollama").json()

    assert body == {"ok": False, "provider": "ollama", "error": failed["error"]}


def test_old_anthropic_health_endpoint_is_absent(monkeypatch):
    probe = AsyncMock()
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)
    assert client.get("/health/anthropic").status_code == 404
    assert "/health/anthropic" not in app.openapi()["paths"]
    assert "/health/ollama" in app.openapi()["paths"]
    probe.assert_not_awaited()


@pytest.mark.parametrize("path", ["/health", "/health/live"])
def test_liveness_never_probes_ollama(monkeypatch, path):
    probe = AsyncMock(side_effect=AssertionError("liveness must not invoke Ollama"))
    monkeypatch.setattr(llm_module, "check_ollama_connection", probe)
    assert client.get(path).status_code == 200
    probe.assert_not_awaited()


def test_root():
    """Test root endpoint."""
    response = client.get("/")
    assert response.status_code == 200
    assert "name" in response.json()
