"""System 2 transport, candidate generation, and raw-log capture edge cases."""

from pathlib import Path
from typing import Any

import httpx
import pytest

from janus.core.config import JanusSettings
from janus.system2.client import (
    GenerationError,
    LocalGenerativeEngine,
    _append_raw_log,
    _extract_content,
    _httpx_transport,
)


class FakeResponse:
    def __init__(self, data: Any):
        self._data = data

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def test_httpx_transport_success(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_post(url: str, json: dict, timeout: float):
        captured.update({"url": url, "json": json, "timeout": timeout})
        return FakeResponse({"choices": []})

    monkeypatch.setattr(httpx, "post", fake_post)
    out = _httpx_transport("http://x/v1", {"a": 1}, 2.5)
    assert out == {"choices": []}
    assert captured == {
        "url": "http://x/v1",
        "json": {"a": 1},
        "timeout": 2.5,
    }


def test_httpx_transport_error_branches(monkeypatch):
    def raise_http(url: str, json: dict, timeout: float):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", raise_http)
    with pytest.raises(GenerationError, match="endpoint error"):
        _httpx_transport("http://x", {}, 1.0)

    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, timeout: FakeResponse(ValueError("not json")),
    )
    with pytest.raises(GenerationError, match="non-JSON"):
        _httpx_transport("http://x", {}, 1.0)


def test_generate_patches_uses_rising_temperatures():
    seen: list[float] = []

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        seen.append(payload["temperature"])
        return {"choices": [{"message": {"content": "ok"}}]}

    settings = JanusSettings(s2_temperature=0.1)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    assert engine.generate_patches("prompt", 3) == ["ok", "ok", "ok"]
    assert seen == [0.1, 0.2, 0.4]


def test_generate_patch_appends_raw_log(tmp_path: Path):
    log = tmp_path / "raw.jsonl"

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        return {"choices": [{"message": {"content": "patch text"}}]}

    engine = LocalGenerativeEngine(
        settings=JanusSettings(s2_log_raw=str(log)), transport=transport
    )
    assert engine.generate_patch("the prompt") == "patch text"
    text = log.read_text()
    assert "the prompt" in text
    assert "patch text" in text


def test_append_raw_log_swallows_oserror(tmp_path: Path):
    _append_raw_log(str(tmp_path / "missing" / "raw.jsonl"), "p", "c")


def test_extract_content_rejects_non_string():
    with pytest.raises(GenerationError, match="empty"):
        _extract_content({"choices": [{"message": {"content": 123}}]})
