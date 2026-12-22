"""#111: targeted verification with full-suite fallback."""

import subprocess

from janus.core.config import JanusSettings
from janus.verification.runner import VerificationRunner


def _capture(monkeypatch):
    captured: list[str] = []

    def fake_run(cmd, **kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return captured


def test_targeted_verification_runs_derived_test_file(tmp_path, monkeypatch):
    (tmp_path / "calc.py").write_text("def f():\n    return 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("def test_f():\n    pass\n")
    captured = _capture(monkeypatch)
    runner = VerificationRunner(JanusSettings(verify_command="pytest -q"))
    result = runner.run(str(tmp_path), changed_files=["calc.py"])
    assert result.passed
    assert len(captured) == 1
    assert "tests/test_calc.py" in captured[0]
    assert "-m pytest" in captured[0]


def test_targeted_verification_falls_back_to_full_suite(tmp_path, monkeypatch):
    (tmp_path / "calc.py").write_text("def f():\n    return 1\n")
    captured = _capture(monkeypatch)
    runner = VerificationRunner(JanusSettings(verify_command="pytest -q"))
    full = runner.run(str(tmp_path))
    targeted = runner.run(str(tmp_path), changed_files=["calc.py"])
    assert full.passed and targeted.passed
    assert captured[0] == captured[1]
    assert "test_" not in captured[1]


def test_targeted_verification_configurable_off(tmp_path, monkeypatch):
    (tmp_path / "calc.py").write_text("def f():\n    return 1\n")
    (tmp_path / "test_calc.py").write_text("def test_f():\n    pass\n")
    captured = _capture(monkeypatch)
    runner = VerificationRunner(
        JanusSettings(verify_command="pytest -q", verify_targeted=False)
    )
    runner.run(str(tmp_path), changed_files=["calc.py"])
    assert "test_calc.py" not in captured[0]


def test_orchestrator_passes_changed_files_to_runner(tmp_path):
    from janus.core.orchestrator import PipelineOrchestrator
    from janus.core.types import (
        IntentType,
        System1Decision,
        VerificationResult,
    )

    (tmp_path / "mod.py").write_text("x = 1\n")
    seen: list[list[str] | None] = []

    class _Runner:
        def run(self, cwd, changed_files=None):
            seen.append(changed_files)
            return VerificationResult(passed=True, exit_code=0, stdout="", stderr="")

    class _S1:
        def evaluate(self, prompt, repo):
            raise AssertionError

        def rank_patches(self, instruction, candidates):
            return list(range(len(candidates)))

    class _S2:
        def generate_patch(self, prompt, temperature=None):
            return (
                "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n"
                ">>>>>>> REPLACE"
            )

    orch = PipelineOrchestrator(
        s1=_S1(), s2=_S2(), runner=_Runner(),
        settings=JanusSettings(max_repair_attempts=0),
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
    assert seen == [["mod.py"]]


def test_orchestrator_still_supports_old_runner_signature(tmp_path):
    from janus.core.orchestrator import PipelineOrchestrator
    from janus.core.types import (
        IntentType,
        System1Decision,
        VerificationResult,
    )

    (tmp_path / "mod.py").write_text("x = 1\n")

    class _OldRunner:
        def run(self, cwd):
            return VerificationResult(passed=True, exit_code=0, stdout="", stderr="")

    class _S1:
        def evaluate(self, prompt, repo):
            raise AssertionError

        def rank_patches(self, instruction, candidates):
            return list(range(len(candidates)))

    class _S2:
        def generate_patch(self, prompt, temperature=None):
            return (
                "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n"
                ">>>>>>> REPLACE"
            )

    orch = PipelineOrchestrator(
        s1=_S1(), s2=_S2(), runner=_OldRunner(),
        settings=JanusSettings(max_repair_attempts=0),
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
