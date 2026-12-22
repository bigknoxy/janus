"""S1 HTTP retry/backoff, prompt-budget handling and typed errors (#109)."""

import httpx
import pytest

from janus.core.config import JanusSettings
from janus.system1 import laya_engine
from janus.system1.laya_engine import LayaDecisionEngine


def _engine(**overrides) -> LayaDecisionEngine:
    engine = LayaDecisionEngine.__new__(LayaDecisionEngine)
    engine._settings = JanusSettings(
        s1_serve_url="http://s1.test", **overrides
    )
    engine._agent = None
    return engine


def _resp(status: int, body: str = "{}") -> httpx.Response:
    return httpx.Response(
        status,
        text=body,
        request=httpx.Request("POST", "http://s1.test/v1/systemone"),
    )


STATE = {"request": "fix calc.py", "repository": "calc.py def f"}
QUESTIONS = {"intent:code_modification": {"type": "noul", "instructions": "x"}}


def test_retries_transient_errors_with_bounded_backoff(monkeypatch):
    calls: list[dict] = []
    sleeps: list[float] = []
    outcomes = [
        httpx.ConnectError("connection reset"),
        _resp(503, "unavailable"),
        _resp(200, '{"answers": {"intent:code_modification": {"noul": 0.9}}}'),
    ]

    def post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(laya_engine.time, "sleep", lambda s: sleeps.append(s))
    engine = _engine(s1_http_max_retries=2, s1_http_backoff_s=0.5)
    result = engine._predict_http(STATE, QUESTIONS)
    assert result["answers"]["intent:code_modification"]["noul"] == 0.9
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


def test_retry_budget_is_bounded(monkeypatch):
    calls = 0

    def post(url, json=None, timeout=None):
        nonlocal calls
        calls += 1
        return _resp(503, "still down")

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(laya_engine.time, "sleep", lambda s: None)
    engine = _engine(s1_http_max_retries=2, s1_http_backoff_s=0.1)
    with pytest.raises(laya_engine.System1BackendError):
        engine._predict_http(STATE, QUESTIONS)
    assert calls == 3


def test_http_400_prompt_budget_raises_clear_typed_error(monkeypatch):
    calls = 0

    def post(url, json=None, timeout=None):
        nonlocal calls
        calls += 1
        return _resp(400, "prompt exceeds maximum context budget (2050 tokens)")

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(laya_engine.time, "sleep", lambda s: None)
    engine = _engine()
    with pytest.raises(laya_engine.System1PromptBudgetError, match="budget|prompt"):
        engine._predict_http(STATE, QUESTIONS)
    assert calls == 1


def test_oversized_local_prompt_rejected_before_post(monkeypatch):
    calls = 0

    def post(url, json=None, timeout=None):
        nonlocal calls
        calls += 1
        return _resp(200, '{"answers": {}}')

    monkeypatch.setattr(httpx, "post", post)
    engine = _engine(s1_prompt_budget_tokens=50)
    huge_state = {"request": "fix " * 10_000, "repository": "x" * 10_000}
    with pytest.raises(laya_engine.System1PromptBudgetError, match="budget|prompt"):
        engine._predict_http(huge_state, QUESTIONS)
    assert calls == 0


def test_retries_timeout_exception(monkeypatch):
    calls = 0

    def post(url, json=None, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("slow")
        return _resp(200, '{"answers": {}}')

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(laya_engine.time, "sleep", lambda s: None)
    engine = _engine(s1_http_max_retries=1, s1_http_backoff_s=0.01)
    assert engine._predict_http(STATE, QUESTIONS) == {"answers": {}}
    assert calls == 2
