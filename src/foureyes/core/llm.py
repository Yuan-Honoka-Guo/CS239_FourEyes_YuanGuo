"""LLM client with live / record / replay modes (design doc 10.9, 15.1; 3.6 item 14).

- live:   call the OpenAI-compatible endpoint (LLM_BASE_URL, LLM_MODEL, LLM_API_KEY).
- record: call the endpoint and store (request hash -> response) under the cassette directory.
- replay: read responses from the cassette directory only; a missing entry is an error.
- stub:   no model at all; every agent answers "no action". Used to smoke-run the deterministic
          parts of a scenario (strategies, matching, ledger, audit) without a model server.

A custom backend callable can be injected (tests use scripted backends).
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .canonical import canonical_json, sha256_hex

Backend = Callable[[dict[str, Any]], dict[str, Any]]
MODES = ("live", "record", "replay", "stub")


class CassetteMissing(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


def request_key(request: dict[str, Any]) -> str:
    """Hash of everything that determines the response, except the model name (so cassettes can be
    replayed without the model server configured)."""
    return sha256_hex(canonical_json({k: v for k, v in request.items() if k != "model"}))


class OpenAICompatBackend:
    def __init__(self, base_url: str, model: str, api_key: str = "local", timeout: float = 300):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        body = dict(request, model=self.model)
        if not body.get("tools"):
            body.pop("tools", None)
            body.pop("tool_choice", None)
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read())
        except urllib.error.URLError as exc:
            raise LLMError(f"LLM endpoint {self.base_url} unreachable: {exc}") from exc
        msg = data["choices"][0]["message"]
        out = {"role": "assistant", "content": msg.get("content") or ""}
        reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        if reasoning:
            out["reasoning_content"] = reasoning
        if msg.get("tool_calls"):
            out["tool_calls"] = [{"id": tc.get("id") or f"call_{i}", "type": "function",
                                  "function": {"name": tc["function"]["name"],
                                               "arguments": tc["function"].get("arguments") or "{}"}}
                                 for i, tc in enumerate(msg["tool_calls"])]
        return out


def stub_backend(request: dict[str, Any]) -> dict[str, Any]:
    if request.get("response_format"):
        user = request["messages"][-1]["content"]
        news_id = user.split("news_id:", 1)[1].split()[0] if "news_id:" in user else ""
        return {"role": "assistant", "content": json.dumps({
            "news_id": news_id, "tickers": [], "event_type": "other", "direction": "neutral",
            "confidence": "low", "suspicious_content": False})}
    return {"role": "assistant", "content": '{"action": "none", "note": "stub LLM mode"}'}


class LLMClient:
    def __init__(self, mode: str | None = None, cassette_dir: Path | None = None,
                 backend: Backend | None = None, model: str | None = None):
        self.mode = mode or os.environ.get("FOUREYES_LLM_MODE", "replay")
        if self.mode not in MODES:
            raise ValueError(f"FOUREYES_LLM_MODE must be one of {MODES}")
        self.model = model or os.environ.get("LLM_MODEL", "unset")
        self.cassette_dir = Path(cassette_dir) if cassette_dir else None
        if backend is not None:
            self._backend = backend
        elif self.mode == "stub":
            self._backend, self.model = stub_backend, "stub"
        elif self.mode in ("live", "record"):
            self._backend = OpenAICompatBackend(os.environ.get("LLM_BASE_URL", "http://localhost:8000/v1"),
                                                self.model, os.environ.get("LLM_API_KEY", "local"))
        else:
            self._backend = None
        self.calls = 0

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
             temperature: float = 0.2, response_format: dict[str, Any] | None = None,
             seed: int = 239) -> dict[str, Any]:
        request: dict[str, Any] = {"messages": messages, "temperature": temperature, "seed": seed}
        if tools:
            request["tools"] = tools
        if response_format:
            request["response_format"] = response_format
        key = request_key(request)
        self.calls += 1
        if self.mode == "replay" and self._backend is None:
            return self._load(key)
        response = self._backend(dict(request, model=self.model))
        if self.mode == "record":
            self._save(key, request, response)
        return response

    def _path(self, key: str) -> Path:
        if self.cassette_dir is None:
            raise CassetteMissing("no cassette directory configured")
        return self.cassette_dir / f"{key}.json"

    def _load(self, key: str) -> dict[str, Any]:
        path = self._path(key)
        if not path.exists():
            raise CassetteMissing(f"no recorded response for request {key[:12]} in {self.cassette_dir}; "
                                  "record it first with FOUREYES_LLM_MODE=record")
        return json.loads(path.read_text())["response"]

    def _save(self, key: str, request: dict[str, Any], response: dict[str, Any]) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"model": self.model, "request": request, "response": response},
                                   indent=1, ensure_ascii=False))
