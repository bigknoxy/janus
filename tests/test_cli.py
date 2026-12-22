"""CLI contracts: S1 backend env precedence and distinct exit codes."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import janus.cli as cli
from janus.core.orchestrator import RunReport, RunStatus
from janus.core.types import IntentType, System1Decision
from janus.system1.mock_engine import MockDecisionEngine


def _decision(intent: IntentType = IntentType.CODE_MODIFICATION) -> System1Decision:
    return System1Decision(
        intent=intent,
        confidence=0.99,
        micro_instruction="x",
        requires_s2=intent == IntentType.CODE_MODIFICATION,
    )


class TestS1BackendPrecedence:
    def test_env_s1_backend_used_when_flag_omitted(self, tmp_path: Path, monkeypatch):
        (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
        seen: list[str] = []

        def fake_build(settings):
            seen.append(settings.s1_backend)
            return MockDecisionEngine(settings=settings)

        monkeypatch.setenv("JANUS_S1_BACKEND", "laya")
        monkeypatch.setattr(cli, "_build_s1", fake_build)
        result = CliRunner().invoke(
            cli.app, ["run", "explain mod.py", "--root", str(tmp_path)]
        )
        assert result.exit_code == 0, result.output
        assert seen == ["laya"]

    def test_explicit_flag_overrides_env(self, tmp_path: Path, monkeypatch):
        (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
        seen: list[str] = []

        def fake_build(settings):
            seen.append(settings.s1_backend)
            return MockDecisionEngine(settings=settings)

        monkeypatch.setenv("JANUS_S1_BACKEND", "laya")
        monkeypatch.setattr(cli, "_build_s1", fake_build)
        result = CliRunner().invoke(
            cli.app,
            ["run", "explain mod.py", "--root", str(tmp_path), "--s1-backend", "mock"],
        )
        assert result.exit_code == 0, result.output
        assert seen == ["mock"]


class TestCliExitCodes:
    @pytest.mark.parametrize(
        ("status", "intent", "expected"),
        [
            (RunStatus.PATCHED_VERIFIED, IntentType.CODE_MODIFICATION, 0),
            (RunStatus.READ_ONLY, IntentType.EXPLANATION, 0),
            (RunStatus.DIRECT_ACTION, IntentType.DIRECT_ACTION, 0),
            (RunStatus.FAILED_ROLLED_BACK, IntentType.CODE_MODIFICATION, 1),
            (RunStatus.ESCALATE, IntentType.UNCLEAR_ESCALATE, 3),
            (RunStatus.ROLLBACK_INCOMPLETE, IntentType.CODE_MODIFICATION, 4),
        ],
    )
    def test_exit_code_mapping(
        self,
        tmp_path: Path,
        monkeypatch,
        status: RunStatus,
        intent: IntentType,
        expected: int,
    ):
        (tmp_path / "mod.py").write_text("x = 1\n")
        report = RunReport(status=status, decision=_decision(intent), message="msg")
        monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
        monkeypatch.setattr(
            cli.PipelineOrchestrator, "run", lambda self, *a, **k: report
        )
        result = CliRunner().invoke(
            cli.app, ["run", "fix mod.py", "--root", str(tmp_path)]
        )
        assert result.exit_code == expected, result.output


def test_exit_code_table_is_total_over_run_status():
    assert set(cli._EXIT_CODES) == set(RunStatus)


def test_doctor_uses_env_s1_backend(monkeypatch, tmp_path):
    import httpx

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "stub"}]}

    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp())
    result = CliRunner().invoke(cli.app, ["doctor", "--root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "system1 (mock)" in result.output
    assert "system1 (laya)" not in result.output


def test_unexpected_internal_error_has_distinct_exit_code(tmp_path, monkeypatch):
    (tmp_path / "mod.py").write_text("x = 1\n")
    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")

    def boom(self, *a, **k):
        raise TypeError("internal bug")

    monkeypatch.setattr(cli.PipelineOrchestrator, "run", boom)
    result = CliRunner().invoke(
        cli.app, ["run", "fix mod.py", "--root", str(tmp_path)]
    )
    assert result.exit_code == 5, result.output
