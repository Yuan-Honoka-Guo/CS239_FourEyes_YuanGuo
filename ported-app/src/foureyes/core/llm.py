"""LLM client with live / record / replay modes (design doc 10.9, 15.1; 3.6 item 14).

- live:   call the OpenAI-compatible endpoint (LLM_BASE_URL, LLM_MODEL, LLM_API_KEY).
- record: call the endpoint and store (request hash -> response) under the cassette directory.
- replay: read responses from the cassette directory only; a missing entry is an error.
- resume: like record, but a request that already has a recorded response is answered from it, so a recording
          that stopped half-way continues where it left off instead of paying for the same calls again.
- stub:   no model at all; every agent answers "no action". Used to smoke-run the deterministic
          parts of a scenario (strategies, matching, ledger, audit) without a model server.

A custom backend callable can be injected (tests use scripted backends).

In replay and stub modes an optional wall-clock delay per call (`delay`, or FOUREYES_LLM_DELAY seconds) slows
a run down for live demos; it does not touch the simulation clock or the recorded requests.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

from .canonical import canonical_json, sha256_hex
from policy_port.adapter import observed_chat  # policy port: execution trace

Backend = Callable[[dict[str, Any]], dict[str, Any]]
MODES = ("live", "record", "resume", "replay", "stub")
MAX_STREAM_SECONDS = 600   # a stream that keeps sending keep-alives without finishing is a stall too


class CassetteMissing(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


def request_key(request: dict[str, Any]) -> str:
    """Hash of everything that determines the response, except the model name (so cassettes can be
    replayed without the model server configured)."""
    return sha256_hex(canonical_json({k: v for k, v in request.items() if k != "model"}))


def assemble_stream(lines: Iterable[bytes], deadline: float | None = None) -> dict[str, Any]:
    """Fold OpenAI-style server-sent events into the body of a non-streaming response, so callers and
    cassettes see the same {"choices": [{"message": ...}]} either way. A stream that ends before [DONE]
    or a finish_reason, or that carries an error event, raises HTTPException and is retried like a drop."""
    content: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finished = False
    for raw in lines:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(f"stream still unfinished after {MAX_STREAM_SECONDS} s")
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue   # blank separators and ": keep-alive" comments
        data = line[5:].strip()
        if data == "[DONE]":
            finished = True
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError as exc:
            raise http.client.HTTPException(f"malformed stream event: {data[:80]}") from exc
        if chunk.get("error"):
            raise http.client.HTTPException(f"stream error: {str(chunk['error'])[:200]}")
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            content.append(delta.get("content") or "")
            reasoning.append(delta.get("reasoning_content") or delta.get("reasoning") or "")
            for tc in delta.get("tool_calls") or []:
                slot = calls.setdefault(tc.get("index", len(calls)), {"id": None, "type": "function",
                                                                     "function": {"name": "", "arguments": ""}})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            finished = finished or bool(choice.get("finish_reason"))
    if not finished:
        raise http.client.HTTPException("stream ended before the response was complete")
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
    if any(reasoning):
        msg["reasoning_content"] = "".join(reasoning)
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {"choices": [{"message": msg}]}


class OpenAICompatBackend:
    def __init__(self, base_url: str, model: str, api_key: str = "local", timeout: float = 30,
                 stream: bool = True):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        # With streaming the socket timeout bounds the silence between chunks, not the whole answer: a long
        # reasoning answer keeps arriving, while a stalled request still fails fast and is retried.
        self.timeout = timeout
        self.stream = stream
        self.json_schema_ok = True

    def _post(self, body: dict[str, Any], retries: int = 5) -> dict[str, Any]:
        """POST with backoff on timeouts, dropped connections, 429 and 5xx; other errors raise at once. Five
        attempts: hosted endpoints sometimes stall several requests in a row, and one failure ends the run."""
        if self.stream:
            body = dict(body, stream=True)
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
        delay = 2.0
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if self.stream:
                        return assemble_stream(resp, deadline=time.monotonic() + MAX_STREAM_SECONDS)
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                    raise
            except (OSError, http.client.HTTPException):
                if attempt == retries - 1:
                    raise
            time.sleep(delay)
            delay *= 2
        raise RuntimeError("unreachable")

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        body = dict(request, model=self.model)
        if not body.get("tools"):
            body.pop("tools", None)
            body.pop("tool_choice", None)
        schema_mode = (body.get("response_format") or {}).get("type") == "json_schema"
        if schema_mode and not self.json_schema_ok:
            # Some OpenAI-compatible servers (e.g. DeepSeek) only accept json_object; the prompt spells out the schema.
            body["response_format"] = {"type": "json_object"}
        try:
            data = self._post(body)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code == 400 and schema_mode and self.json_schema_ok and "response_format" in detail:
                self.json_schema_ok = False
                return self(request)
            raise LLMError(f"LLM endpoint {self.base_url} returned HTTP {exc.code}: {detail}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise LLMError(f"LLM endpoint {self.base_url} unreachable: {exc!r}") from exc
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
                 backend: Backend | None = None, model: str | None = None, delay: float | None = None):
        self.mode = mode or os.environ.get("FOUREYES_LLM_MODE", "replay")
        self.delay = float(os.environ.get("FOUREYES_LLM_DELAY", "0") if delay is None else delay)
        if self.mode not in MODES:
            raise ValueError(f"FOUREYES_LLM_MODE must be one of {MODES}")
        self.model = model or os.environ.get("LLM_MODEL", "unset")
        self.cassette_dir = Path(cassette_dir) if cassette_dir else None
        if backend is not None:
            self._backend = backend
        elif self.mode == "stub":
            self._backend, self.model = stub_backend, "stub"
        elif self.mode in ("live", "record", "resume"):
            # Hosted endpoints occasionally stall a request (~3% on DeepSeek). Responses are streamed, so LLM_TIMEOUT
            # is the longest silence allowed between chunks; long reasoning answers no longer time out.
            # LLM_STREAM=0 falls back to one blocking read (the timeout then bounds the whole answer).
            self._backend = OpenAICompatBackend(os.environ.get("LLM_BASE_URL", "http://localhost:8000/v1"),
                                                self.model, os.environ.get("LLM_API_KEY", "local"),
                                                float(os.environ.get("LLM_TIMEOUT", "30")),
                                                stream=os.environ.get("LLM_STREAM", "1") != "0")
        else:
            self._backend = None
        self.calls = 0
        self.reused = 0                # resume mode: calls answered from an earlier recording
        self.used: set[str] = set()    # cassette keys this run read or wrote

    @observed_chat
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
        if self.delay > 0 and self.mode in ("replay", "stub"):
            time.sleep(self.delay)   # wall clock only: paces a demo, the simulation clock is unaffected
        self.used.add(key)
        if self.mode == "replay" and self._backend is None:
            return self._load(key)
        if self.mode == "resume" and self.cassette_dir is not None and self._path(key).exists():
            self.reused += 1
            return self._load(key)
        response = self._backend(dict(request, model=self.model))
        if self.mode in ("record", "resume"):
            self._save(key, request, response)
        return response

    def prune(self) -> int:
        """Delete recorded responses this run did not use, so the folder holds exactly one run's answers."""
        if self.cassette_dir is None or not self.cassette_dir.exists():
            return 0
        stale = [p for p in self.cassette_dir.glob("*.json") if p.stem not in self.used]
        for p in stale:
            p.unlink()
        return len(stale)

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
