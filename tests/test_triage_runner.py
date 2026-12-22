"""Verification runner timeout + failure triage formatting edge cases."""

import sys

from janus.core.config import JanusSettings
from janus.core.types import VerificationResult
from janus.verification.runner import VerificationRunner
from janus.verification.triage import triage_failure


def _result(
    exit_code: int = 1, stdout: str = "", stderr: str = ""
) -> VerificationResult:
    return VerificationResult(
        passed=exit_code == 0, exit_code=exit_code, stdout=stdout, stderr=stderr
    )


def test_triage_extracts_project_frame_and_error_line():
    stderr = (
        'Traceback (most recent call last):\n'
        '  File "/other/lib.py", line 1, in <module>\n'
        '  File "/proj/pkg/mod.py", line 42, in f\n'
        'ValueError: bad value\n'
    )
    note = triage_failure(_result(stderr=stderr), project_root="/proj")
    assert "ValueError: bad value" in note
    assert "/proj/pkg/mod.py:42" in note


def test_triage_prefers_pytest_details_and_dedupes():
    stdout = (
        "FAILED tests/test_a.py::test_x - assert 1 == 2\n"
        "E   assert 1 == 2\n"
        "E   assert 1 == 2\n"
    )
    note = triage_failure(_result(stdout=stdout))
    assert note.startswith("Fix: FAILED tests/test_a.py::test_x")
    assert " | " in note
    assert note.count("E   assert 1 == 2") == 1


def test_triage_falls_back_to_last_line_and_empty_output():
    assert triage_failure(_result(stdout="plain failure tail\n")) == (
        "Fix: plain failure tail"
    )
    assert triage_failure(_result(exit_code=7)) == "Fix: exit code 7 with no output"


def test_runner_timeout_returns_typed_failure(tmp_path):
    settings = JanusSettings(
        verify_timeout_s=0.05,
        verify_command=f"{sys.executable} -c 'import time; time.sleep(1)'",
    )
    result = VerificationRunner(settings).run(cwd=str(tmp_path))
    assert result.passed is False
    assert result.exit_code == -1
    assert "verification timed out after 0.05s" in result.stderr


def test_runner_passes_command_override(tmp_path):
    result = VerificationRunner().run(cwd=str(tmp_path), command=f"{sys.executable} -c 'print(1)'")
    assert result.passed is True
    assert result.exit_code == 0
    assert "1" in result.stdout
