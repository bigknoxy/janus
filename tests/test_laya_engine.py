"""Laya engine branches without a checkpoint: construction, HTTP, ranking."""

import sys
import types
from typing import Any

import httpx
import pytest

from janus.core.config import JanusSettings
from janus.core.types import IntentType
from janus.system1 import laya_engine
from janus.system1.laya_engine import LayaDecisionEngine


class StubAgent:
    def __init__(self, answers: dict[str, Any]):
        self.answers = answers
        self.calls: list[tuple[dict, dict]] = []

    def predict(self, state: dict, questions: dict) -> dict[str, Any]:
        self.calls.append((state, questions))
        return {"answers": self.answers}


class FakeResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def test_init_raises_when_laya_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "laya", None)
    with pytest.raises(RuntimeError, match="laya is not installed"):
        LayaDecisionEngine(JanusSettings())


def test_init_loads_laya_in_process(monkeypatch):
    fake = types.ModuleType("laya")
    captured: dict[str, Any] = {}

    def load(checkpoint: str, subfolder: str | None = None):
        captured["checkpoint"] = checkpoint
        captured["subfolder"] = subfolder
        return StubAgent({})

    fake.load = load  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "laya", fake)
    engine = LayaDecisionEngine(
        JanusSettings(s1_checkpoint="cp", s1_subfolder="")
    )
    assert engine._agent is not None
    assert captured == {"checkpoint": "cp", "subfolder": None}


def test_init_serve_url_skips_laya_import():
    engine = LayaDecisionEngine(JanusSettings(s1_serve_url="http://s1"))
    assert engine._agent is None


def test_predict_http_success_and_error(monkeypatch):
    engine = LayaDecisionEngine(
        JanusSettings(s1_serve_url="http://s1/", s1_subfolder="typed")
    )
    seen: dict[str, Any] = {}

    def fake_post(url: str, json: dict, timeout: float):
        seen.update({"url": url, "json": json, "timeout": timeout})
        return FakeResponse({"answers": {"ok": 1}})

    monkeypatch.setattr(httpx, "post", fake_post)
    out = engine._predict_http({"request": "x"}, {"q": {}})
    assert out == {"answers": {"ok": 1}}
    assert seen["url"] == "http://s1/v1/systemone"
    assert seen["json"]["model"] == "typed"
    assert seen["timeout"] == 180.0

    engine_no_model = LayaDecisionEngine(
        JanusSettings(s1_serve_url="http://s1", s1_subfolder="")
    )
    seen.clear()
    monkeypatch.setattr(httpx, "post", fake_post)
    engine_no_model._predict_http({}, {})
    assert "model" not in seen["json"]

    def raise_http(url: str, json: dict, timeout: float):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", raise_http)
    with pytest.raises(RuntimeError, match="laya-serve backend"):
        engine._predict_http({}, {})

    class BadJson(FakeResponse):
        def json(self):
            raise ValueError("bad json")

    monkeypatch.setattr(httpx, "post", lambda *a, **k: BadJson({}))
    with pytest.raises(RuntimeError, match="laya-serve backend"):
        engine._predict_http({}, {})


def test_rank_patches_agent_and_http(monkeypatch):
    engine = LayaDecisionEngine(JanusSettings(s1_serve_url="http://s1"))
    engine._agent = StubAgent(
        {"patch:0": {"noul": 0.2}, "patch:1": {"noul": 0.9}}
    )
    assert engine.rank_patches("fix", ["a", "b"]) == [1, 0]
    assert engine._agent.calls

    engine_http = LayaDecisionEngine(JanusSettings(s1_serve_url="http://s1"))
    monkeypatch.setattr(
        engine_http,
        "_predict_http",
        lambda state, questions: {
            "answers": {"patch:0": {"noul": 0.1}, "patch:1": {"noul": 0.2}}
        },
    )
    assert engine_http.rank_patches("fix", ["a", "b"]) == [0, 1]


def test_evaluate_empty_answers_escalates():
    engine = LayaDecisionEngine(JanusSettings(s1_serve_url="http://s1"))
    engine._agent = StubAgent({})
    decision = engine.evaluate("fix mod.py", "mod.py def add(a, b)")
    assert decision.intent == IntentType.UNCLEAR_ESCALATE
    assert decision.requires_s2 is False


def test_evaluate_http_path_pinned_file(monkeypatch):
    engine = LayaDecisionEngine(JanusSettings(s1_serve_url="http://s1"))
    answers = {
        "intent:code_modification": {"noul": 0.9},
        "intent:explanation": {"noul": 0.1},
        "file:mod.py": {"noul": 0.8},
    }
    monkeypatch.setattr(
        engine,
        "_predict_http",
        lambda state, questions: {"answers": answers},
    )
    decision = engine.evaluate("fix mod.py", "mod.py def add(a, b)")
    assert decision.intent == IntentType.CODE_MODIFICATION
    assert decision.target_files == ["mod.py"]
    assert decision.requires_s2 is True


def test_files_for_symbols_ignores_signature_lines():
    summary = "def add(a, b)\nmod.py def add(a, b)"
    assert laya_engine._files_for_symbols(["add"], summary) == ["mod.py"]
