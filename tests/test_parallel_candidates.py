"""#111: optional parallel candidate generation, serial default, governor respected."""

import contextlib
import threading
import time
from typing import Any

from janus.core.config import JanusSettings
from janus.system2.client import LocalGenerativeEngine


def _json_payload(content: str = "ok") -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


def test_candidate_generation_serial_by_default():
    active = 0
    max_active = 0
    lock = threading.Lock()

    def transport(url, payload, timeout):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return _json_payload()

    engine = LocalGenerativeEngine(settings=JanusSettings(), transport=transport)
    out = engine.generate_patches("fix", 3)
    assert len(out) == 3
    assert max_active == 1


def test_candidate_generation_parallel_when_configured():
    active = 0
    max_active = 0
    lock = threading.Lock()

    def transport(url, payload, timeout):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.08)
        with lock:
            active -= 1
        return _json_payload()

    settings = JanusSettings(s2_candidate_concurrency=3)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    out = engine.generate_patches("fix", 3)
    assert len(out) == 3
    assert max_active >= 2


def test_parallel_candidates_respect_governor(tmp_path, monkeypatch):
    from janus.core import orchestrator as orch_mod
    from janus.core.types import IntentType, System1Decision

    events: list[str] = []

    class _Gov:
        def __init__(self, *args, **kwargs):
            pass

        def wait(self, clock=None):
            events.append("wait")

    class _S2:
        def generate_patches(self, prompt, n=1):
            events.append("generate")
            return ["candidate"] * n

    class _S1:
        def evaluate(self, prompt, repo):
            raise AssertionError

        def rank_patches(self, instruction, candidates):
            return list(range(len(candidates)))

    class _Runner:
        def run(self, cwd):
            raise AssertionError("not reached")

    monkeypatch.setattr(orch_mod, "LoadGovernor", _Gov)
    settings = JanusSettings(s1_rank_candidates=2, max_repair_attempts=0)
    (tmp_path / "mod.py").write_text("x = 1\n")
    orch = orch_mod.PipelineOrchestrator(
        s1=_S1(), s2=_S2(), runner=_Runner(), settings=settings
    )
    decision = System1Decision(
        intent=IntentType.CODE_MODIFICATION,
        confidence=0.99,
        target_files=["mod.py"],
        micro_instruction="fix",
        requires_s2=True,
    )
    # First generation event must follow governor wait.
    with contextlib.suppress(Exception):
        orch.run_forced(decision, str(tmp_path))
    assert events and events[0] == "wait"


def test_parallel_fallback_for_single_candidate_engine(tmp_path, monkeypatch):
    from janus.core import orchestrator as orch_mod
    from janus.core.types import IntentType, System1Decision

    active = 0
    max_active = 0
    lock = threading.Lock()

    class _S2:
        def generate_patch(self, prompt, temperature=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE"

    class _S1:
        def evaluate(self, prompt, repo):
            raise AssertionError

        def rank_patches(self, instruction, candidates):
            return list(range(len(candidates)))

    class _Runner:
        def run(self, cwd, changed_files=None):
            from janus.core.types import VerificationResult

            return VerificationResult(passed=True, exit_code=0, stdout="", stderr="")

    (tmp_path / "mod.py").write_text("x = 1\n")
    settings = JanusSettings(
        s1_rank_candidates=3,
        s2_candidate_concurrency=3,
        max_repair_attempts=0,
    )
    orch = orch_mod.PipelineOrchestrator(
        s1=_S1(), s2=_S2(), runner=_Runner(), settings=settings
    )
    decision = System1Decision(
        intent=IntentType.CODE_MODIFICATION,
        confidence=0.99,
        target_files=["mod.py"],
        micro_instruction="fix mod.py",
        requires_s2=True,
    )
    report = orch.run_forced(decision, str(tmp_path))
    assert report.status.value == "patched_verified"
    assert max_active >= 2


def test_boolean_parallel_value_enables_multiple_slots():
    settings = JanusSettings(s2_candidate_concurrency=True)
    assert settings.s2_candidate_concurrency > 1


def test_default_pipeline_stays_serial(tmp_path):
    # no concurrency setting -> default 1, serial engine path
    settings = JanusSettings()
    assert settings.s2_candidate_concurrency == 1
