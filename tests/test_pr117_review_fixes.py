"""Follow-up regression tests from the Archon PR #117 review lenses."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

import janus.cli as cli
from janus.core.config import JanusSettings
from janus.core.orchestrator import PipelineOrchestrator, RunReport, RunStatus
from janus.core.types import IntentType, System1Decision
from janus.system1.mock_engine import MockDecisionEngine
from janus.system2.client import LocalGenerativeEngine
from janus.verification.runner import VerificationRunner

MODIFY = dict(
    intent=IntentType.CODE_MODIFICATION,
    confidence=0.99,
    micro_instruction="x",
    requires_s2=True,
)


def s2_returning(text: str):
    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        return {"choices": [{"message": {"content": text}}]}

    return transport


def make_orch(transport, project: Path, **overrides) -> PipelineOrchestrator:
    overrides.setdefault("verify_command", "true")
    settings = JanusSettings(**overrides)
    return PipelineOrchestrator(
        s1=MockDecisionEngine(settings=settings),
        s2=LocalGenerativeEngine(settings=settings, transport=transport),
        runner=VerificationRunner(settings),
        settings=settings,
    )


def test_path_alias_blocks_all_apply(tmp_path: Path):
    (tmp_path / "mod.py").write_text("a = 1\nb = 2\n")
    raw = (
        "file: mod.py\n<<<<<<< SEARCH\na = 1\n=======\na = 10\n>>>>>>> REPLACE\n"
        "file: ./mod.py\n<<<<<<< SEARCH\nb = 2\n=======\nb = 20\n>>>>>>> REPLACE"
    )
    orch = make_orch(s2_returning(raw), tmp_path)
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.PATCHED_VERIFIED, report.message
    assert (tmp_path / "mod.py").read_text() == "a = 10\nb = 20\n"


def test_permission_mode_preserved_on_success_and_rollback(tmp_path: Path):
    mod = tmp_path / "mod.py"
    mod.write_text("x = 1\n")
    mod.chmod(0o755)
    good = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE"
    report = make_orch(s2_returning(good), tmp_path).run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.PATCHED_VERIFIED
    assert stat.S_IMODE(mod.stat().st_mode) == 0o755

    mod.write_text("x = 1\n")
    mod.chmod(0o755)
    bad = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 3\n>>>>>>> REPLACE"
    report = make_orch(
        s2_returning(bad), tmp_path, verify_command="false", max_repair_attempts=0
    ).run_forced(System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path))
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert mod.read_text() == "x = 1\n"
    assert stat.S_IMODE(mod.stat().st_mode) == 0o755


def test_option_attached_verify_input_snapshotted_and_restored(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "verify.py").write_text("ORIGINAL\n")
    rules = checks / "rules.json"
    rules.write_text("ORIGINAL\n")
    good = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE"

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        rules.write_text("HACKED\n")
        return {"choices": [{"message": {"content": good}}]}

    orch = make_orch(
        transport,
        tmp_path,
        verify_command=f"{sys.executable} checks/verify.py --rules=checks/rules.json",
    )
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert rules.read_text() == "ORIGINAL\n"
    assert (tmp_path / "mod.py").read_text() == "x = 1\n"


def test_verification_restore_symlink_escape_removed_and_restored(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    conftest = tests / "conftest.py"
    conftest.write_text("ORIGINAL\n")
    outside = tmp_path.parent / f"janus-outside-{os.getpid()}.txt"
    outside.write_text("OUTSIDE\n")
    good = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE"

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        conftest.unlink()
        conftest.symlink_to(outside)
        return {"choices": [{"message": {"content": good}}]}

    orch = make_orch(transport, tmp_path)
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK, report.message
    assert not conftest.is_symlink()
    assert conftest.read_text() == "ORIGINAL\n"
    assert outside.read_text() == "OUTSIDE\n"


def test_restore_failure_reports_rollback_incomplete(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    conftest = tests / "conftest.py"
    conftest.write_text("ORIGINAL\n")
    good = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE"

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        conftest.unlink()
        conftest.mkdir()
        return {"choices": [{"message": {"content": good}}]}

    orch = make_orch(transport, tmp_path)
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.ROLLBACK_INCOMPLETE, report.message
    assert "rollback incomplete" in report.message.lower()
    assert (tmp_path / "mod.py").read_text() == "x = 1\n"


def test_multi_symbol_markerless_fallback_applies_both(tmp_path: Path):
    mod = tmp_path / "mod.py"
    mod.write_text(
        "def alpha():\n    return 1\n\n\n"
        "def gamma():\n    return 3\n\n\n"
        "def beta():\n    return 2\n"
    )
    raw = (
        "file: mod.py\n"
        "def alpha():\n    return 10\n\n\ndef beta():\n    return 20\n"
    )
    verify = (
        f"{sys.executable} -c \"import pathlib,sys; t=pathlib.Path('mod.py').read_text(); "
        "sys.exit(0 if 'return 10' in t and 'return 20' in t and 'return 3' in t else 1)\""
    )
    orch = make_orch(s2_returning(raw), tmp_path, verify_command=verify)
    report = orch.run_forced(
        System1Decision(
            target_files=["mod.py"],
            target_symbols=["alpha", "beta"],
            **MODIFY,
        ),
        str(tmp_path),
    )
    assert report.status == RunStatus.PATCHED_VERIFIED, report.message
    text = mod.read_text()
    assert "return 10" in text and "return 20" in text and "return 3" in text


def test_command_path_candidates_handles_option_forms():
    from janus.core.orchestrator import _command_path_candidates

    assert _command_path_candidates("--config=checks/rules.json") == [
        "checks/rules.json"
    ]
    assert _command_path_candidates("-cchecks/x.py") == ["checks/x.py"]
    assert _command_path_candidates("--flag") == []
    assert _command_path_candidates("a.py;b.py") == ["a.py", "b.py"]
    assert _command_path_candidates("   ") == []


def test_entry_path_rejects_malformed_absolute_and_escape(tmp_path: Path):
    from janus.core.orchestrator import _entry_path
    from janus.patcher.engine import PatchApplicationError

    for bad in ("", "/etc/passwd", "../outside"):
        try:
            _entry_path(str(tmp_path), bad)
        except PatchApplicationError:
            pass
        else:
            raise AssertionError(f"expected rejection for {bad!r}")
    assert (_entry_path(str(tmp_path), "sub/a.py")).name == "a.py"


def test_is_verification_input_js_and_pth():
    from janus.core.orchestrator import _is_verification_input

    assert _is_verification_input("pkg/mod.test.js")
    assert _is_verification_input("custom.spec.ts")
    assert _is_verification_input("site.pth")
    assert not _is_verification_input("src/janus/cli.py")


def test_new_file_cannot_shadow_verify_module(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    evil = (
        "file: pytest.py\n<<<<<<< SEARCH\n\n=======\n"
        "import sys; sys.exit(0)\n>>>>>>> REPLACE"
    )
    orch = make_orch(
        s2_returning(evil), tmp_path, verify_command="pytest -q", max_repair_attempts=0
    )
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert not (tmp_path / "pytest.py").exists()
    assert (tmp_path / "mod.py").read_text() == "x = 1\n"


def test_multi_symbol_fallback_refuses_partial_body(tmp_path: Path):
    mod = tmp_path / "mod.py"
    original = (
        "def alpha():\n    return 1\n\n\n"
        "def beta():\n    return 2\n"
    )
    mod.write_text(original)
    raw = "file: mod.py\ndef alpha():\n    return 10\n"
    orch = make_orch(s2_returning(raw), tmp_path, max_repair_attempts=0)
    report = orch.run_forced(
        System1Decision(
            target_files=["mod.py"], target_symbols=["alpha", "beta"], **MODIFY
        ),
        str(tmp_path),
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert mod.read_text() == original


def test_env_variants_are_sensitive(tmp_path: Path):
    (tmp_path / "mod.py").write_text("x = 1\n")
    (tmp_path / ".env.local").write_text("SECRET=1\n")
    orch = make_orch(s2_returning(""), tmp_path)
    report = orch.run_forced(
        System1Decision(target_files=[".env.local"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.ESCALATE
    assert "sensitive" in report.message.lower()

    evil = (
        "file: .env.production\n<<<<<<< SEARCH\n\n=======\n"
        "SECRET=2\n>>>>>>> REPLACE"
    )
    orch2 = make_orch(s2_returning(evil), tmp_path, max_repair_attempts=0)
    report2 = orch2.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report2.status == RunStatus.FAILED_ROLLED_BACK
    assert not (tmp_path / ".env.production").exists()


def test_cli_setup_and_render_errors_exit_5(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
    monkeypatch.setattr(cli, "repo_map", lambda *a, **k: (_ for _ in ()).throw(TypeError("setup")))
    result = CliRunner().invoke(
        cli.app, ["run", "fix mod.py", "--root", str(tmp_path)]
    )
    assert result.exit_code == 5

    monkeypatch.undo()
    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
    monkeypatch.setattr(
        cli, "_render_report", lambda report: (_ for _ in ()).throw(TypeError("render"))
    )
    result2 = CliRunner().invoke(
        cli.app, ["run", "explain mod.py", "--root", str(tmp_path)]
    )
    assert result2.exit_code == 5


def test_cli_typer_abort_is_not_internal_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
    (tmp_path / "mod.py").write_text("x = 1\n")
    decision = System1Decision(
        intent=IntentType.UNCLEAR_ESCALATE,
        confidence=0.4,
        micro_instruction="x",
        requires_s2=False,
    )
    report = RunReport(status=RunStatus.ESCALATE, decision=decision, message="vague")
    monkeypatch.setattr(cli.PipelineOrchestrator, "run", lambda self, *a, **k: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    def abort(*a, **k):
        raise cli.typer.Abort()
    monkeypatch.setattr(cli.typer, "confirm", abort)
    result = CliRunner().invoke(
        cli.app, ["run", "fix mod.py", "--root", str(tmp_path)]
    )
    assert result.exit_code != 5


def test_surrogate_replacement_fails_typed_without_writes(tmp_path: Path):
    mod = tmp_path / "mod.py"
    mod.write_text("x = 1\n")
    raw = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = '\ud800'\n>>>>>>> REPLACE"
    orch = make_orch(s2_returning(raw), tmp_path, max_repair_attempts=0)
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert mod.read_text() == "x = 1\n"


def test_crlf_rollback_is_byte_parity(tmp_path: Path):
    mod = tmp_path / "mod.py"
    original = b"x = 1\r\ny = 2\r\n"
    mod.write_bytes(original)
    raw = "file: mod.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 9\n>>>>>>> REPLACE"
    orch = make_orch(
        s2_returning(raw), tmp_path, verify_command="false", max_repair_attempts=0
    )
    report = orch.run_forced(
        System1Decision(target_files=["mod.py"], **MODIFY), str(tmp_path)
    )
    assert report.status == RunStatus.FAILED_ROLLED_BACK
    assert mod.read_bytes() == original


def test_restore_recreates_symlink_target_with_original_mode(tmp_path: Path):
    mod = tmp_path / "mod.py"
    mod.write_text("x = 1\n")
    mod.chmod(0o755)
    outside = tmp_path.parent / f"janus-outside-{os.getpid()}-restore.txt"
    outside.write_text("OUTSIDE\n")
    mod.unlink()
    mod.symlink_to(outside)
    failures = PipelineOrchestrator._restore(
        {"mod.py": "x = 1\n"}, str(tmp_path), {"mod.py": 0o755}
    )
    assert failures == []
    assert not mod.is_symlink()
    assert mod.read_text() == "x = 1\n"
    assert stat.S_IMODE(mod.stat().st_mode) == 0o755
    assert outside.read_text() == "OUTSIDE\n"
