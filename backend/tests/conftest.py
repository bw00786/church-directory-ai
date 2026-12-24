"""Test configuration."""

import importlib.util
import pytest
import sys
from pathlib import Path

import httpx

# Add backend to path
sys.path.insert(0, str(Path(__file__).parent.parent))

# The EasyWorship agent is standalone: CI runs its tests with pytest and httpx
# only. Without the backend's dependencies there is no backend state to reset.
_BACKEND_INSTALLED = importlib.util.find_spec("pydantic_settings") is not None

@pytest.fixture(autouse=True)
def _block_unmocked_http(monkeypatch):
	"""Fail closed before HTTP opens a socket, including localhost Ollama.

	In-process ASGI/TestClient and explicit MockTransport requests remain usable.
	pytest.fail is deliberately not an Exception: model fallback handlers must
	not swallow an accidental real request and let the test pass.
	"""
	def blocked(*args, **kwargs):
		pytest.fail("Unmocked HTTP is forbidden in backend tests; use MockTransport")

	async def async_blocked(*args, **kwargs):
		blocked()

	monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
	monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_blocked)


@pytest.fixture(autouse=True)
def _fresh_memory_capability():
	"""The memory gate is one object for the process: a test that makes the
	database fail must not leave it closed for the next test."""
	if not _BACKEND_INSTALLED:
		yield
		return
	from app.memory.capability import memory_capability

	memory_capability.reset()
	yield
	memory_capability.reset()


@pytest.fixture(autouse=True)
def _fresh_director_model():
	"""The director's model state and token calibration are process-wide: a
	test that reports a missing model or a dense tokenizer must not change
	the next test's cycles or prompt budget."""
	if not _BACKEND_INSTALLED:
		yield
		return
	from app.agents.director_model import director_model_state
	from app.ai.prompt_builder import token_calibration

	director_model_state.reset()
	token_calibration.reset()
	yield
	director_model_state.reset()
	token_calibration.reset()
