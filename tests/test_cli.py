"""CLI contracts: S1 backend env precedence and distinct exit codes."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
from typer.testing import CliRunner

import janus.cli as cli
from janus.core.config import JanusSettings
from janus.core.orchestrator import RunReport, RunStatus
from janus.core.types import IntentType, System1Decision, VerificationResult
from janus.system1.mock_engine import MockDecisionEngine

runner = CliRunner()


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


class _Response:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self._payload = payload or {"data": [{"id": "m1"}, {}]}

    def json(self) -> dict[str, Any]:
        return self._payload


def test_run_explanation_with_overrides(tmp_path: Path):
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
    result = runner.invoke(
        cli.app,
        [
            "run",
            "explain mod.py",
            "--root",
            str(tmp_path),
            "--s1-backend",
            "mock",
            "--model",
            "stub-model",
            "--s2-url",
            "http://127.0.0.1:9/v1",
            "--threshold",
            "0.5",
        ],
    )
    assert result.exit_code == 0
    assert "read_only" in result.output


def test_run_prompts_when_prompt_missing(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    result = runner.invoke(
        cli.app,
        ["run", "--root", str(tmp_path), "--s1-backend", "mock"],
        input="explain mod.py\n",
    )
    assert result.exit_code == 0
    assert "read_only" in result.output


def test_build_s1_laya_and_unknown(monkeypatch):
    from janus.system1 import laya_engine

    class FakeLaya:
        def __init__(self, settings):
            self.settings = settings

    monkeypatch.setattr(laya_engine, "LayaDecisionEngine", FakeLaya)
    built = cli._build_s1(JanusSettings(s1_backend="laya"))
    assert isinstance(built, FakeLaya)
    assert isinstance(cli._build_s1(JanusSettings(s1_backend="mock")), MockDecisionEngine)
    with pytest.raises(typer.BadParameter, match="unknown s1 backend"):
        cli._build_s1(JanusSettings(s1_backend="bogus"))


def test_render_report_statuses():
    decision = _decision()
    ver = VerificationResult(passed=True, exit_code=0, stdout="", stderr="")
    verified = RunReport(
        status=RunStatus.PATCHED_VERIFIED, decision=decision, verification=ver
    )
    assert cli._render_report(verified) == 0
    expected = {
        RunStatus.FAILED_ROLLED_BACK: 1,
        RunStatus.ESCALATE: 3,
        RunStatus.ROLLBACK_INCOMPLETE: 4,
        RunStatus.READ_ONLY: 0,
        RunStatus.DIRECT_ACTION: 0,
    }
    for status, code in expected.items():
        report = RunReport(status=status, decision=decision, message="msg")
        assert cli._render_report(report) == code


def test_run_escalation_confirm_forces_attempt(monkeypatch, tmp_path):
    forced_calls: list[System1Decision] = []

    class FakeOrchestrator:
        def __init__(self, s1, s2, settings):
            self.s1, self.s2, self.settings = s1, s2, settings

        def run(self, prompt, root, summary):
            decision = _decision(IntentType.UNCLEAR_ESCALATE)
            return RunReport(status=RunStatus.ESCALATE, decision=decision, message="gate")

        def run_forced(self, decision, root):
            forced_calls.append(decision)
            return RunReport(status=RunStatus.PATCHED_VERIFIED, decision=decision)

    class _TtyStdin:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(cli, "PipelineOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(cli, "LocalGenerativeEngine", lambda settings: object())
    monkeypatch.setattr(cli, "_build_s1", lambda settings: object())
    monkeypatch.setattr(cli.sys, "stdin", _TtyStdin())
    monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: True)

    with pytest.raises(typer.Exit) as exc:
        cli.run(
            prompt="make it work",
            root=str(tmp_path),
            s1_backend="mock",
            yes=False,
        )
    assert exc.value.exit_code == 0
    assert len(forced_calls) == 1
    assert forced_calls[0].intent == IntentType.CODE_MODIFICATION
    assert forced_calls[0].requires_s2 is True


def test_doctor_mock_backend_and_s2(monkeypatch, tmp_path: Path):
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
    seen: list[str] = []

    def fake_get(url: str, timeout: float = 0.0):
        seen.append(url)
        return _Response()

    monkeypatch.setattr(httpx, "get", fake_get)
    result = runner.invoke(
        cli.app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--s1-backend",
            "mock",
            "--s2-url",
            "http://stub/v1",
        ],
    )
    assert result.exit_code == 0
    assert "system1 (mock)" in result.output
    assert "system2 endpoint" in result.output
    assert "repo map" in result.output
    assert "http://stub/v1/models" in seen


def test_doctor_laya_installed_and_missing(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(httpx, "get", lambda url, timeout=0.0: _Response())
    monkeypatch.setitem(__import__("sys").modules, "laya", types.ModuleType("laya"))
    installed = runner.invoke(
        cli.app,
        ["doctor", "--root", str(tmp_path), "--s1-backend", "laya"],
    )
    assert "system1 (laya)" in installed.output

    monkeypatch.setitem(__import__("sys").modules, "laya", None)
    missing = runner.invoke(
        cli.app,
        ["doctor", "--root", str(tmp_path), "--s1-backend", "laya"],
    )
    assert "pip install janus-code" in missing.output


def test_doctor_http_backend_paths(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("JANUS_S1_SERVE_URL", "http://s1.local/")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, timeout=0.0: _Response(200, {"data": []})
        if url.endswith("/models")
        else _Response(200),
    )
    ok = runner.invoke(
        cli.app,
        ["doctor", "--root", str(tmp_path), "--s1-backend", "mock"],
    )
    assert "reachable: http://s1.local" in ok.output

    def get_503(url: str, timeout: float = 0.0):
        if url.endswith("/models"):
            raise httpx.ConnectError("down")
        return _Response(503)

    monkeypatch.setattr(httpx, "get", get_503)
    bad = runner.invoke(
        cli.app,
        ["doctor", "--root", str(tmp_path), "--s1-backend", "mock"],
    )
    assert "HTTP error 503" in bad.output
    assert "system2 endpoint" in bad.output

    def get_boom(url: str, timeout: float = 0.0):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", get_boom)
    boom = runner.invoke(
        cli.app,
        ["doctor", "--root", str(tmp_path), "--s1-backend", "mock"],
    )
    assert "connection refused" in boom.output
