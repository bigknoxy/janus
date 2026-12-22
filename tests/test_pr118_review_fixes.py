"""Follow-up regression tests from the Archon PR #118 review lenses."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from janus.context.ast_pruner import (
    definition_names,
    extract_symbol,
    language_for_path,
    symbol_entries,
)
from janus.context.repo_map import repo_map
from janus.core.config import JanusSettings
from janus.core.orchestrator import PipelineOrchestrator, RunStatus
from janus.core.types import IntentType, PatchBlock, System1Decision, VerificationResult
from janus.patcher.engine import apply_patch
from janus.system1.laya_engine import (
    LayaDecisionEngine,
    System1PromptBudgetError,
    _path_pinned,
)
from janus.system2.client import LocalGenerativeEngine
from janus.verification.runner import VerificationRunner


def test_config_boolean_env_strings(monkeypatch):
    monkeypatch.setenv("JANUS_S2_CANDIDATE_CONCURRENCY", "true")
    assert JanusSettings().s2_candidate_concurrency == 8
    monkeypatch.setenv("JANUS_S2_CANDIDATE_CONCURRENCY", "false")
    assert JanusSettings().s2_candidate_concurrency == 1


def test_path_pinned_boundaries():
    assert _path_pinned("src/myutil.py", "fix ./src/myutil.py")
    assert _path_pinned("src/myutil.py", "fix src/myutil.py")
    assert not _path_pinned("src/util.py", "fix my-util.py")
    assert not _path_pinned("a.py", "see a.py.bak")
    assert not _path_pinned("src/myutil.py", "fix util.py")
    assert not _path_pinned("src/myutil.py", "fix my-util.py")


def test_language_for_path_shared_mapping():
    assert language_for_path("a.py") == "python"
    assert language_for_path("a.js") == "javascript"
    assert language_for_path("a.mjs") == "javascript"
    assert language_for_path("a.jsx") == "javascript"
    assert language_for_path("a.ts") == "javascript"


def test_js_ast_anchor_uses_shared_language_mapping():
    from janus.patcher.engine import PatchApplicationError

    content = "function calcTax(amount) {\n  return amount * 2;\n}\n"
    patch = PatchBlock(
        file_path="app.js",
        search_block="function calcTax(amount) { return amount * 2; }",
        replace_block="function calcTax(amount) {\n  return amount * 3;\n}",
    )
    out = apply_patch(content, patch)
    assert out == "function calcTax(amount) {\n  return amount * 3;\n}\n"

    # A declarator span cannot be replaced with a function declaration.
    arrow_content = "const helper = (x) => x * 2;\n"
    bad = PatchBlock(
        file_path="app.js",
        search_block="function helper(x) { return x * 2; }",
        replace_block="function helper(x) { return x * 3; }",
    )
    try:
        apply_patch(arrow_content, bad)
    except PatchApplicationError:
        pass
    else:
        raise AssertionError("symbol kind mismatch must be rejected")


def test_js_flatten_keeps_generator_and_function_expression(tmp_path: Path):
    (tmp_path / "app.js").write_text(
        "export function* genItems(x) {\n  yield x;\n}\n\n"
        "const handler = function (x) {\n  return x;\n};\n\n"
        "const longArrow = (alpha, beta, gamma, delta, epsilon, zeta, eta, theta, "
        "iota, kappa) => alpha;\n"
    )
    text = repo_map(str(tmp_path))
    assert "genItems" in text
    assert "handler" in text
    assert "=>" in text


def test_definition_names_handles_generator_and_function_expression():
    names = definition_names(
        "export function* gen(x) | const handler = async function (x) | const a = (x) => x"
    )
    assert set(names) == {"gen", "handler", "a"}


def test_targeted_verification_explicit_test_path_not_appended(tmp_path: Path, monkeypatch):
    (tmp_path / "calc.py").write_text("x = 1\n")
    (tmp_path / "test_calc.py").write_text("def test_calc(): pass\n")
    (tmp_path / "test_smoke.py").write_text("def test_smoke(): pass\n")
    captured: list[str] = []

    def fake_run(cmd, **kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("janus.verification.runner.subprocess.run", fake_run)
    runner = VerificationRunner(JanusSettings(verify_command="pytest -q test_smoke.py"))
    runner.run(str(tmp_path), changed_files=["calc.py"])
    assert len(captured) == 1
    assert "test_smoke.py" in captured[0]
    assert "test_calc.py" not in captured[0]


def test_parallel_candidates_preserve_order_and_temperatures():
    def transport(url, payload, timeout):
        temp = float(payload["temperature"])
        time.sleep(max(0.0, 0.05 - temp * 0.02))
        return {"choices": [{"message": {"content": str(temp)}}]}

    settings = JanusSettings(s2_temperature=0.0, s2_candidate_concurrency=3)
    engine = LocalGenerativeEngine(settings=settings, transport=transport)
    assert engine.generate_patches("fix", 3) == ["0.0", "0.2", "0.4"]


def test_duplicate_name_slice_parity():
    src = "def total():\n    return 1\n\n\nclass Box:\n    def total(self):\n        return 2\n"
    entries = dict(symbol_entries(src))
    assert entries["total"] == extract_symbol(src, "total")
    assert entries["total"].startswith("def total")


def test_default_serial_path_old_engine_single_candidate():
    class OldS2:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls = 0

        def generate_patch(self, prompt: str, temperature: float | None = None) -> str:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            time.sleep(0.01)
            self.active -= 1
            return "patch"

    class S1:
        def __init__(self):
            self.candidates: list[str] = []

        def evaluate(self, *a, **k):
            raise AssertionError

        def rank_patches(self, instruction, candidates):
            self.candidates = list(candidates)
            return list(range(len(candidates)))

    s2 = OldS2()
    s1 = S1()
    settings = JanusSettings(s1_rank_candidates=3)
    orch = PipelineOrchestrator(s1, s2, settings=settings)
    raw, arbitration = orch._generate_and_rank("prompt", "fix")
    assert raw == "patch"
    assert s2.calls == 1 and s2.max_active == 1
    assert s1.candidates == []
    assert arbitration is None


def test_orchestrator_js_symbol_slice_applies(tmp_path: Path):
    (tmp_path / "calc.js").write_text(
        "export function calcTax(amount) {\n  return amount * 0.2;\n}\n"
    )
    patch = (
        "file: calc.js\n<<<<<<< SEARCH\n  return amount * 0.2;\n"
        "=======\n  return amount * 0.3;\n>>>>>>> REPLACE"
    )

    class S2:
        def generate_patch(self, prompt: str, temperature: float | None = None) -> str:
            assert "calcTax" in prompt
            return patch

    class Runner:
        def run(self, cwd: str) -> VerificationResult:
            return VerificationResult(passed=True, exit_code=0, stdout="", stderr="")

    class S1:
        def evaluate(self, *a, **k):
            raise AssertionError

        def rank_patches(self, i, c):
            return list(range(len(c)))

    settings = JanusSettings(verify_command="true")
    orch = PipelineOrchestrator(S1(), S2(), runner=Runner(), settings=settings)
    decision = System1Decision(
        intent=IntentType.CODE_MODIFICATION,
        confidence=0.99,
        target_files=["calc.js"],
        target_symbols=["calcTax"],
        micro_instruction="fix calcTax in calc.js",
        requires_s2=True,
    )
    report = orch.run_modify(decision, str(tmp_path))
    assert report.status == RunStatus.PATCHED_VERIFIED, report.message
    assert "amount * 0.3" in (tmp_path / "calc.js").read_text()


def test_s1_prompt_budget_enforced_in_process():
    class StubAgent:
        def predict(self, state, questions):
            raise AssertionError("budget must reject before predict")

    settings = JanusSettings(s1_backend="laya", s1_prompt_budget_tokens=1)
    engine = LayaDecisionEngine.__new__(LayaDecisionEngine)
    engine._settings = settings
    engine._agent = StubAgent()
    with pytest.raises(System1PromptBudgetError):
        engine.evaluate("fix mod.py", "mod.py def fix()")


def test_path_pinned_sentence_punctuation_and_dot_slash_path():
    assert _path_pinned("calc.py", "fix calc.py.")
    assert _path_pinned("src/myutil.py", "fix ./src/myutil.py.")
    assert _path_pinned("./src/myutil.py", "fix src/myutil.py")
    assert not _path_pinned("a.py", "see a.py.bak.")


def test_js_const_symbol_slice_includes_declaration(tmp_path: Path):
    src = (
        "export const helper = (x) => x * 2;\n\n"
        "const local = function (x) { return x; };\n"
    )
    entries = dict(symbol_entries(src, "javascript"))
    assert entries["helper"].startswith("export const helper")
    assert entries["local"].startswith("const local = function")


def test_targeted_verification_skips_compound_and_bare_dir_args(tmp_path: Path):
    import subprocess

    from janus.verification.runner import _has_explicit_test_path, _is_pytest_command

    tokens_compound = ["python", "-m", "pytest", "-q", "&&", "ruff", "check"]
    assert not _is_pytest_command(tokens_compound)
    assert _has_explicit_test_path(["python", "-m", "pytest", "-q", "tests"])
    assert not _has_explicit_test_path(["python", "-m", "pytest", "-q"])
    assert not _has_explicit_test_path(
        ["python", "-m", "pytest", "-q", "-m", "not slow"]
    )

    (tmp_path / "calc.py").write_text("x = 1\n")
    (tmp_path / "test_calc.py").write_text("def test_calc(): pass\n")
    captured: list[str] = []

    def fake_run(cmd, **kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import janus.verification.runner as runner_mod

    original = runner_mod.subprocess.run
    runner_mod.subprocess.run = fake_run
    try:
        runner = VerificationRunner(
            JanusSettings(verify_command="pytest -q && ruff check")
        )
        runner.run(str(tmp_path), changed_files=["calc.py"])
    finally:
        runner_mod.subprocess.run = original
    assert captured and "test_calc.py" not in captured[0]


def test_s1_default_budget_trims_file_questions_instead_of_failing():
    class StubAgent:
        def __init__(self):
            self.questions: dict = {}

        def predict(self, state, questions):
            self.questions = questions
            return {
                "answers": {
                    "intent:code_modification": {"noul": 0.7},
                    "intent:explanation": {"noul": 0.2},
                    "intent:direct_action": {"noul": 0.1},
                    "intent:escalate": {"noul": 0.1},
                }
            }

    files = "\n".join(
        f"src/mod{i}.py def func_{i}(x): return x" for i in range(40)
    )
    agent = StubAgent()
    engine = LayaDecisionEngine.__new__(LayaDecisionEngine)
    engine._settings = JanusSettings(s1_backend="laya")
    engine._agent = agent
    decision = engine.evaluate("make it better", files)
    assert decision is not None
    assert agent.questions
