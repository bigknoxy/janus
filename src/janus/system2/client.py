"""System 2 client: OpenAI-compatible chat endpoint (Ollama, llama-server,
vLLM, the laptop's proxy — anything speaking /v1/chat/completions).

Transport is constructor-injected (DIP): tests pass a stub callable, never
mock the network. Errors surface as GenerationError — the orchestrator
decides whether failure is retryable, not the client.
"""

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from janus.core.config import JanusSettings
from janus.system2.prompt_templates import system_prompt

_LOG_LOCK = threading.Lock()
_CANDIDATE_TEMPERATURES = (0.0, 0.2, 0.4)


def candidate_temperature(base_temperature: float, index: int) -> float:
    """Single owner for the JB-3 candidate temperature ladder."""
    temps = (base_temperature, *_CANDIDATE_TEMPERATURES[1:])
    return temps[min(max(index, 0), len(temps) - 1)]


def candidate_temperatures(base_temperature: float, n: int) -> list[float]:
    return [candidate_temperature(base_temperature, i) for i in range(max(n, 1))]


class GenerationError(Exception):
    """The generative endpoint failed or returned an unusable payload."""


TransportFn = Callable[[str, dict[str, Any], float], dict[str, Any]]


def _httpx_transport(url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    try:
        resp = httpx.post(url, json=payload, timeout=timeout_s)
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as e:
        raise GenerationError(f"endpoint error: {e}") from e
    except ValueError as e:
        raise GenerationError(f"endpoint returned non-JSON: {e}") from e


class LocalGenerativeEngine:
    """GenerativeEngineProtocol over any OpenAI-compatible local server."""

    def __init__(
        self,
        settings: JanusSettings | None = None,
        transport: TransportFn | None = None,
    ) -> None:
        self._settings = settings or JanusSettings()
        self._transport = transport or _httpx_transport

    def generate_patches(self, prompt: str, n: int = 1) -> list[str]:
        """JB-3: N candidates at rising temperatures for rank diversity.

        Serial by default; optional bounded parallelism via
        s2_candidate_concurrency while preserving candidate order.
        """
        temps = candidate_temperatures(self._settings.s2_temperature, n)
        workers = min(
            len(temps), max(1, int(getattr(self._settings, "s2_candidate_concurrency", 1)))
        )
        if workers <= 1:
            return [self.generate_patch(prompt, temperature=t) for t in temps]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self.generate_patch, prompt, temperature=t) for t in temps
            ]
            return [future.result() for future in futures]

    def generate_patch(self, prompt: str, temperature: float | None = None) -> str:
        s = self._settings
        payload = {
            "model": s.s2_model,
            "temperature": s.s2_temperature if temperature is None else temperature,
            "max_tokens": s.s2_max_tokens,
            "stream": False,
            "messages": [
                {"role": "system", "content": system_prompt()},
                {"role": "user", "content": prompt},
            ],
        }
        url = f"{s.s2_base_url.rstrip('/')}/chat/completions"
        data = self._call_transport_with_retries(url, payload)
        content = _extract_content(data)
        if s.s2_log_raw:
            _append_raw_log(s.s2_log_raw, prompt, content)
        return content


    def _call_transport_with_retries(
        self, url: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Invoke the transport with a bounded retry budget for transient failures."""
        s = self._settings
        attempts = 1 + s.s2_http_max_retries
        last_err: GenerationError | None = None
        for attempt in range(attempts):
            if attempt > 0:
                time.sleep(s.s2_http_backoff_s * (2 ** (attempt - 1)))
            try:
                return self._transport(url, payload, s.s2_timeout_s)
            except GenerationError as e:
                last_err = e
        assert last_err is not None  # loop always runs at least once
        raise last_err


def _append_raw_log(path: str, prompt: str, content: str) -> None:
    """Dev capture: every raw S2 reply is corpus for the falsifier suite."""
    import json
    from pathlib import Path

    try:
        with _LOG_LOCK, Path(path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"prompt": prompt, "raw": content}) + "\n")
    except OSError:
        pass


def _extract_content(data: dict[str, Any]) -> str:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise GenerationError(f"malformed chat completion payload: {e}") from e
    if not isinstance(content, str) or not content.strip():
        raise GenerationError("model returned empty content")
    return content
