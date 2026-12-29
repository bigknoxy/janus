"""Acceptance: System 2 retries transient transport failures with a bounded budget."""

import pytest

from janus.core.config import JanusSettings
from janus.system2.client import GenerationError, LocalGenerativeEngine


def _ok_payload():
    return {"choices": [{"message": {"content": "patched"}}]}


def test_defaults():
    s = JanusSettings()
    assert s.s2_http_max_retries == 2
    assert s.s2_http_backoff_s == pytest.approx(0.5)


def test_retries_then_succeeds():
    calls = []

    def transport(url, payload, timeout):
        calls.append(url)
        if len(calls) < 3:
            raise GenerationError("endpoint error: transient")
        return _ok_payload()

    settings = JanusSettings(s2_http_max_retries=2, s2_http_backoff_s=0.0)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    assert engine.generate_patch("hi", temperature=0.0) == "patched"
    assert len(calls) == 3


def test_raises_after_budget_exhausted():
    calls = []

    def transport(url, payload, timeout):
        calls.append(url)
        raise GenerationError("endpoint error: down")

    settings = JanusSettings(s2_http_max_retries=2, s2_http_backoff_s=0.0)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    with pytest.raises(GenerationError):
        engine.generate_patch("hi", temperature=0.0)
    assert len(calls) == 3


def test_zero_retries_means_single_attempt():
    calls = []

    def transport(url, payload, timeout):
        calls.append(url)
        raise GenerationError("endpoint error: down")

    settings = JanusSettings(s2_http_max_retries=0, s2_http_backoff_s=0.0)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    with pytest.raises(GenerationError):
        engine.generate_patch("hi", temperature=0.0)
    assert len(calls) == 1
