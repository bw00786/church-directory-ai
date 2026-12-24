"""An in-process stand-in for an Ollama server.

It answers ``/api/tags``, ``/api/show`` and ``/api/chat`` through an
``httpx.MockTransport``, so the director's real client stack (langchain's
ChatOllama over the ollama client) is exercised without opening a socket.
Each knob is one way a real server misbehaves: slow, cold, gone, replying
with something that is not the decision JSON, or cut off at the output limit.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import httpx
from langchain_ollama import ChatOllama

BASE_URL = "http://ollama.test:11434"
MODEL = "director-fast:latest"
CONTINUE = '{"decision": "continue", "confidence": 0.5, "reason": "ok", "actions": []}'
CUT_TO_PASTOR = (
    '{"decision": "transition", "confidence": 0.95, "reason": "pastor is speaking", '
    '"actions": [{"type": "PTZ_SELECT_ROLE", "camera_role": "pastor"}]}'
)


class FakeOllama:
    def __init__(
        self,
        *,
        tags: tuple[str, ...] = (MODEL,),
        context_length: int = 32768,
        capabilities: tuple[str, ...] = ("completion",),
    ) -> None:
        self.tags = list(tags)
        self.context_length = context_length
        self.capabilities = list(capabilities)
        self.reply = CONTINUE
        self.delay = 0.0  # seconds before /api/chat answers
        self.down = False  # nothing answers: connection refused
        self.drop_chat = False  # /api/chat: the connection is cut mid-reply
        self.done_reason = "stop"
        self.load_ms = 0  # what the server says the model load took
        self.prompt_tokens: Optional[int] = None
        self.output_tokens = 40
        self.chats = 0
        self.cancelled = 0
        self.in_flight = 0
        self.most_in_flight = 0
        self.paths: list[str] = []
        self.last_chat: dict[str, Any] = {}
        self.transport = httpx.MockTransport(self._handle)

    # -- the server ---------------------------------------------------------
    async def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": tag, "model": tag} for tag in self.tags]}
            )
        if path == "/api/show":
            return httpx.Response(
                200,
                json={
                    "capabilities": self.capabilities,
                    "model_info": {
                        "general.architecture": "fake",
                        "fake.context_length": self.context_length,
                    },
                },
            )
        if path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": MODEL,
                            "model": MODEL,
                            "size": 6_000_000_000,
                            "size_vram": 5_500_000_000,
                        }
                    ]
                },
            )
        if path == "/api/chat":
            return await self._chat(request)
        return httpx.Response(404)

    async def _chat(self, request: httpx.Request) -> httpx.Response:
        self.chats += 1
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        self.last_chat = json.loads(request.content)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.drop_chat:
                raise httpx.ReadError("connection reset", request=request)
            return httpx.Response(
                200, content=self._stream(), headers={"content-type": "application/x-ndjson"}
            )
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1

    def _stream(self) -> bytes:
        final: dict[str, Any] = {
            "model": MODEL,
            "created_at": "2026-01-01T00:00:00Z",
            "done": True,
            "message": {"role": "assistant", "content": self.reply},
            "done_reason": self.done_reason,
            "eval_count": self.output_tokens,
            "eval_duration": 800_000_000,
            "prompt_eval_duration": 400_000_000,
        }
        if self.load_ms:
            final["load_duration"] = self.load_ms * 1_000_000
        if self.prompt_tokens is not None:
            final["prompt_eval_count"] = self.prompt_tokens
        return (json.dumps(final) + "\n").encode()

    # -- the director's client against this server ---------------------------
    def client(self) -> ChatOllama:
        from app.ai.decision import director_decision_json_schema
        from app.config import settings

        return ChatOllama(
            model=MODEL,
            base_url=BASE_URL,
            temperature=0.0,
            num_predict=settings.ai_director_max_tokens,
            num_ctx=settings.ollama_num_ctx,
            keep_alive=settings.ollama_keep_alive,
            format=director_decision_json_schema(),
            client_kwargs={"timeout": 30, "trust_env": False, "transport": self.transport},
        )

    def user_prompt(self) -> str:
        return self.last_chat["messages"][1]["content"]
