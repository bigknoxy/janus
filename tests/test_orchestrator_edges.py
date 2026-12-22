"""Orchestrator branches: direct actions, retries, fallback, rollback edges."""

from pathlib import Path

import pytest

from janus.core.config import JanusSettings
from janus.core.orchestrator import (
    PipelineOrchestrator,
    RunStatus,
    _fit_slices,
    _whole_slice_fallback,
)
from janus.core.types import IntentType, PatchBlock, System1Decision
from janus.patcher.engine import PatchApplicationError
from janus.system1.mock_engine import MockDecisionEngine
from janus.system2.client import GenerationError


def test_whole_slice_fallback_fenced_and_empty():
    slices = {"mod.py": "def f():\n    return 1"}
    closed = "file: mod.py\n```python\ndef f():\n    return 2\n```"
    out = _whole_slice_fallback(closed, slices)
    assert len(out) == 1
    assert out[0].replace_block == "def f():\n    return 2"

    open_fence = "file: mod.py\n```\ndef f():\n    return 3"
    out = _whole_slice_fallback(open_fence, slices)
    assert out[0].replace_block == "def f():\n    return 3"

    assert _whole_slice_fallback("file: mod.py\n   \n", slices) == []


def test_fit_slices_keeps_files_under_per_file_budget():
    slices = {"small.py": "x" * 5, "big.py": "y" * 100}
    fitted = _fit_slices(slices, budget_chars=30)
    assert fitted["small.py"] == "x" * 5
    assert "...[truncated for context budget]..." in fitted["big.py"]
    assert len(fitted["big.py"]) < 100


def test_run_direct_action_skips_generation(tmp_path: Path):
    class DirectS1:
        def evaluate(self, prompt: str, summary: str) -> System1Decision:
            return System1Decision(
                intent=IntentType.DIRECT_ACTION,
                confidence=1.0,
                micro_instruction=prompt,
                requires_s2=False,
            )

        def rank_patches(self, instruction: str, candidates: list[str]) -> list[int]:
            return list(range(len(candidates)))

    class NeverS2:
        def generate_patch(self, prompt: str) -> str:
            raise AssertionError("S2 must not be called for direct actions")

    orch = PipelineOrchestrator(DirectS1(), NeverS2())  # type: ignore[arg-type]
    report = orch.run("run the tests", str(tmp_path), "")
    assert report.status == RunStatus.DIRECT_ACTION


def test_generation_error_is_retried_then_fails_cleanly(tmp_path: Path):
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n")

    class FailingS2:
        def __init__(self) -> None:
            self.calls = 0

        def generate_patch(self, prompt: str) -> str:
            self.calls += 1
            raise GenerationError("boom")

    settings = JanusSettings(max_repair_attempts=1)
    s2 = FailingS2()
    orch = PipelineOrchestrator(
        MockDecisionEngine(settings=settings, confidence=0.99),
        s2,
        settings=settings,
    )
    report = orch.run("fix mod.py", str(tmp_path), "mod.py def f()")
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert s2.calls == 2
    assert "GenerationError: boom" in report.message


def _patch(path: str, search: str, replace: str) -> PatchBlock:
    return PatchBlock(file_path=path, search_block=search, replace_block=replace)


def test_apply_and_write_pathless_falls_back_to_single_known_file(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1\n")
    orch = PipelineOrchestrator(MockDecisionEngine(), MockDecisionEngine())  # type: ignore[arg-type]
    orch._apply_and_write(
        [
            _patch("a.py", "x = 1", "x = 2"),
            _patch("", "x = 2", "x = 3"),
        ],
        str(tmp_path),
        {},
        {"a.py"},
    )
    assert (tmp_path / "a.py").read_text() == "x = 3\n"


def test_apply_and_write_pathless_falls_back_to_single_candidate(tmp_path: Path):
    # Pathless create patch: disambiguation cannot match a missing file, so
    # the len(universe)==1 fallback must name the sole candidate.
    orch = PipelineOrchestrator(MockDecisionEngine(), MockDecisionEngine())  # type: ignore[arg-type]
    orch._apply_and_write(
        [_patch("", "", "x = 2\n")],
        str(tmp_path),
        {},
        {"new.py"},
    )
    assert (tmp_path / "new.py").read_text() == "x = 2\n"


def test_apply_and_write_read_error_and_create_requires_empty_search(tmp_path: Path):
    (tmp_path / "adir").mkdir()
    orch = PipelineOrchestrator(MockDecisionEngine(), MockDecisionEngine())  # type: ignore[arg-type]
    with pytest.raises(PatchApplicationError, match="cannot read"):
        orch._apply_and_write(
            [_patch("adir", "", "x")],
            str(tmp_path),
            {},
            {"adir"},
        )
    with pytest.raises(PatchApplicationError, match="does not exist"):
        orch._apply_and_write(
            [_patch("new.py", "x", "y")],
            str(tmp_path),
            {},
        )


def test_disambiguate_skips_unreadable_candidates(tmp_path: Path):
    (tmp_path / "adir").mkdir()
    patch = _patch("", "nope", "x")
    assert (
        PipelineOrchestrator._disambiguate_target(
            patch, {"adir", "missing.py", "a.py"}, str(tmp_path)
        )
        is None
    )
