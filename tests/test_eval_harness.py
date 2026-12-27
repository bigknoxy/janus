"""Eval harness regressions for #102 (created-file detection / verify_command)
and #112 (ledger append policy, outcome math, single fixture validation,
S1 preflight)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dev"))

import eval as eval_mod  # noqa: E402

from janus.core.config import JanusSettings  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_s1_cache():
    eval_mod._S1_CACHE.clear()
    yield
    eval_mod._S1_CACHE.clear()


class _StubS2:
    def __init__(self, output: str):
        self._output = output

    def generate_patch(self, prompt: str) -> str:
        return self._output


CREATE_OK_FIXTURE = {
    "name": "create_ok",
    "prompt": "fix get_value in mod.py so the tests can import helper",
    "files": {"mod.py": "def get_value():\n    return 1\n"},
    "tests": {
        "test_mod.py": (
            "from helper import VALUE\n\n"
            "def test_value():\n"
            "    assert VALUE == 2\n"
        )
    },
}

CREATE_HELPER_PATCH = (
    "file: helper.py\n"
    "<<<<<<< SEARCH\n"
    "=======\n"
    "VALUE = 2\n"
    ">>>>>>> REPLACE"
)

MOD_FIXTURE = {
    "name": "mod_fix",
    "prompt": "fix add in mod.py: it subtracts instead of adding",
    "files": {"mod.py": "def add(a, b):\n    return a - b  # BUG\n"},
    "tests": {"test_mod.py": "from mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"},
}

MOD_PATCH = (
    "file: mod.py\n"
    "<<<<<<< SEARCH\n"
    "def add(a, b):\n"
    "    return a - b  # BUG\n"
    "=======\n"
    "def add(a, b):\n"
    "    return a + b\n"
    ">>>>>>> REPLACE"
)


def _mock_settings() -> JanusSettings:
    return JanusSettings(s1_backend="mock")


def _make_corpus(tmp_path: Path, fixtures: list[dict]) -> Path:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for fx in fixtures:
        (corpus / f"{fx['name']}.json").write_text(json.dumps(fx))
    return corpus


def _row(fixture: str, mode: str, outcome: str) -> dict:
    return {
        "fixture": fixture,
        "mode": mode,
        "outcome": outcome,
        "seconds": 1.0,
        "status": "patched_verified",
        "repair_note": None,
    }


# --- #102: verify_command contract ----------------------------------------


def test_verify_command_default_and_custom_parsing():
    assert eval_mod.build_verify_argv("/py", None) == ["/py", "-m", "pytest", "-q"]
    assert eval_mod.build_verify_argv("/py", "") == ["/py", "-m", "pytest", "-q"]
    argv = eval_mod.build_verify_argv("/py", "pytest test_x.py")
    assert argv == ["/py", "-m", "pytest", "test_x.py"]
    assert argv.count("pytest") == 1  # no double pytest prefix
    argv = eval_mod.build_verify_argv(
        "/py", "pytest -q 'test x.py' -k \"a and b\""
    )
    assert argv == ["/py", "-m", "pytest", "-q", "test x.py", "-k", "a and b"]
    assert eval_mod.build_verify_argv("/py", "python -m pytest -q test_x.py") == [
        "python",
        "-m",
        "pytest",
        "-q",
        "test_x.py",
    ]


def test_run_fixture_create_file_counts_as_passed(monkeypatch):
    monkeypatch.setattr(
        eval_mod, "LocalGenerativeEngine", lambda settings: _StubS2(CREATE_HELPER_PATCH)
    )
    row = eval_mod.run_fixture(
        CREATE_OK_FIXTURE, "full", _mock_settings(), sys.executable
    )
    assert row["outcome"] == "PASSED", row


def test_run_fixture_corrupt_created_file_is_corrupt(monkeypatch):
    monkeypatch.setattr(
        eval_mod, "LocalGenerativeEngine", lambda settings: _StubS2(CREATE_HELPER_PATCH)
    )
    # Runner accepted the created file, but the harness's independent suite
    # check is red: a newly created broken file must be CORRUPT, not SAFE-FAIL.
    monkeypatch.setattr(eval_mod, "_tests_green", lambda *a, **k: False)
    row = eval_mod.run_fixture(
        CREATE_OK_FIXTURE, "full", _mock_settings(), sys.executable
    )
    assert row["outcome"] == "CORRUPT", row


def test_run_fixture_custom_verify_command_override(monkeypatch):
    fixture = dict(MOD_FIXTURE)
    fixture["name"] = "custom_verify"
    fixture["verify_command"] = "pytest -q test_mod.py"
    # If the harness naively appends verify_command to `pytest -q`, this extra
    # failing test is collected / or the argv is malformed. A full override
    # selects only test_mod.py and the patched fixture passes.
    fixture["tests"] = {
        **fixture["tests"],
        "test_unrelated.py": "def test_unrelated():\n    assert False\n",
    }
    monkeypatch.setattr(
        eval_mod, "LocalGenerativeEngine", lambda settings: _StubS2(MOD_PATCH)
    )
    row = eval_mod.run_fixture(
        fixture, "full", _mock_settings(), sys.executable
    )
    assert row["outcome"] == "PASSED", row


# --- #112: fixture validation once, S1 preflight, ledger policy ----------


def test_validate_fixture_detects_red_green_and_expect():
    red = {
        "name": "red_fx",
        "files": {"mod.py": "def f():\n    return 1\n"},
        "tests": {"test_mod.py": "from mod import f\n\ndef test_f():\n    assert f() == 2\n"},
    }
    green = {
        "name": "green_fx",
        "files": {"mod.py": "def f():\n    return 1\n"},
        "tests": {"test_mod.py": "from mod import f\n\ndef test_f():\n    assert f() == 1\n"},
    }
    expect_green = dict(green, name="expect_fx", expect="ESCALATE_OR_READONLY")
    assert eval_mod.validate_fixture(red, sys.executable) is None
    assert eval_mod.validate_fixture(green, sys.executable) is not None
    assert eval_mod.validate_fixture(expect_green, sys.executable) is None


def _patch_main_deps(monkeypatch):
    monkeypatch.setattr(eval_mod, "_s2_healthy", lambda settings: True)
    monkeypatch.setattr(eval_mod, "preflight_s1", lambda settings, modes: None)
    monkeypatch.setattr(eval_mod, "validate_fixture", lambda fixture, python, timeout_s=120: None)
    run_calls: list[tuple[str, str]] = []

    def fake_run(fixture, mode, settings, python):
        run_calls.append((fixture["name"], mode))
        return {
            "fixture": fixture["name"],
            "mode": mode,
            "outcome": "PASSED",
            "seconds": 0.0,
        }

    monkeypatch.setattr(eval_mod, "run_fixture", fake_run)
    ledger_calls: list[list[dict]] = []
    monkeypatch.setattr(
        eval_mod, "append_ledger", lambda rows, root: ledger_calls.append(rows)
    )
    return run_calls, ledger_calls


@pytest.mark.parametrize(
    ("extra_args", "expect_append"),
    [
        (["--mode", "full"], False),                     # single mode
        (["--mode", "full", "--mode", "no-gate"], False),  # incomplete matrix
        (["--fixture", "fx"], False),                   # fixture subset
        (["--repeat", "2"], False),                     # repeat run
        ([], True),                                     # complete full matrix
        (["--mode", "full", "--append-ledger"], True),  # explicit opt-in
        (["--append-ledger"], True),
    ],
)
def test_main_ledger_append_only_for_complete_matrix(
    tmp_path, monkeypatch, extra_args, expect_append
):
    corpus = _make_corpus(tmp_path, [{"name": "fx"}])
    _, ledger_calls = _patch_main_deps(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["eval.py", "--corpus", str(corpus), *extra_args]
    )
    assert eval_mod.main() == 0
    assert len(ledger_calls) == (1 if expect_append else 0)


def test_main_validates_each_fixture_once_not_per_mode(tmp_path, monkeypatch):
    corpus = _make_corpus(tmp_path, [{"name": "fx1"}, {"name": "fx2"}])
    _, _ = _patch_main_deps(monkeypatch)
    validated: list[str] = []

    def spy_validate(fixture, python, timeout_s=120):
        validated.append(fixture["name"])
        return None

    monkeypatch.setattr(eval_mod, "validate_fixture", spy_validate)
    monkeypatch.setattr(sys, "argv", ["eval.py", "--corpus", str(corpus)])
    assert eval_mod.main() == 0
    assert sorted(validated) == ["fx1", "fx2"]
    assert len(validated) == 2  # once each, not once per mode


def test_main_bad_fixture_skips_pipeline_and_exits_nonzero(tmp_path, monkeypatch):
    corpus = _make_corpus(tmp_path, [{"name": "bad_fx"}])
    run_calls, _ = _patch_main_deps(monkeypatch)
    def always_bad(fixture, python, timeout_s=120):
        return "still green before fix"

    monkeypatch.setattr(eval_mod, "validate_fixture", always_bad)
    monkeypatch.setattr(sys, "argv", ["eval.py", "--corpus", str(corpus)])
    assert eval_mod.main() == 1
    assert run_calls == []


def test_bad_no_gate_outcomes_match_emitted_outcomes():
    bad = set(eval_mod.BAD_NO_GATE_OUTCOMES)
    assert "FAILED" not in bad
    assert bad <= set(eval_mod.EMITTED_OUTCOMES)


def test_ledger_and_summarize_do_not_count_failed_outcome(tmp_path):
    rows = [
        _row("fx", "full", "PASSED"),
        _row("fx", "no-gate", "FAILED"),
    ]
    eval_mod.append_ledger(rows, tmp_path)
    run = json.loads((tmp_path / "eval_ledger.json").read_text())["runs"][-1]
    assert run["gate_saves"] == 0
    md = eval_mod.summarize(rows)
    assert "gate saved 0" in md


def test_preflight_s1_reports_missing_laya_loudly(monkeypatch):
    def boom(settings):
        raise RuntimeError("laya is not installed; run pip install janus-code[laya]")

    monkeypatch.setattr(eval_mod, "_construct_laya_s1", boom)
    err = eval_mod.preflight_s1(JanusSettings(s1_backend="laya"), eval_mod.MODES)
    assert err is not None
    assert "laya" in err.lower()


def test_preflight_s1_skips_when_only_no_gate(monkeypatch):
    def boom(settings):
        raise RuntimeError("should not be constructed")

    monkeypatch.setattr(eval_mod, "_construct_laya_s1", boom)
    assert eval_mod.preflight_s1(JanusSettings(s1_backend="laya"), ["no-gate"]) is None


def test_main_aborts_before_rows_when_s1_unavailable(tmp_path, monkeypatch, capsys):
    corpus = _make_corpus(tmp_path, [{"name": "fx"}])
    run_calls, ledger_calls = _patch_main_deps(monkeypatch)
    monkeypatch.setattr(
        eval_mod, "preflight_s1", lambda settings, modes: "laya is not installed"
    )
    monkeypatch.setattr(sys, "argv", ["eval.py", "--corpus", str(corpus)])
    rc = eval_mod.main()
    captured = capsys.readouterr()
    assert rc != 0
    assert run_calls == []
    assert ledger_calls == []
    assert "s1" in captured.err.lower()


# --- Eval tiers: the history/ family runs on its own cadence ----------------


def _make_tiered_corpus(tmp_path: Path) -> Path:
    corpus = _make_corpus(tmp_path, [{"name": "fx_fast"}])
    histories = corpus / "history"
    histories.mkdir()
    (histories / "fx_history.json").write_text(json.dumps({"name": "fx_history"}))
    return corpus


def test_main_tier_fast_skips_history_fixtures_and_keeps_ledger(tmp_path, monkeypatch):
    corpus = _make_tiered_corpus(tmp_path)
    run_calls, ledger_calls = _patch_main_deps(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["eval.py", "--corpus", str(corpus), "--tier", "fast"]
    )
    assert eval_mod.main() == 0
    assert {name for name, _ in run_calls} == {"fx_fast"}
    assert len(ledger_calls) == 1


def test_main_tier_history_runs_only_history_and_never_ledgers(tmp_path, monkeypatch):
    corpus = _make_tiered_corpus(tmp_path)
    run_calls, ledger_calls = _patch_main_deps(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["eval.py", "--corpus", str(corpus), "--tier", "history"]
    )
    assert eval_mod.main() == 0
    assert {name for name, _ in run_calls} == {"fx_history"}
    # A full 3-mode history matrix is still not a complete scored matrix: the
    # public ledger charts would drop to a ceiling no patch can lift.
    assert ledger_calls == []


def test_is_complete_matrix_rejects_history_tier():
    assert eval_mod.is_complete_matrix(list(eval_mod.MODES), None, 1) is True
    assert eval_mod.is_complete_matrix(list(eval_mod.MODES), None, 1, "fast") is True
    assert eval_mod.is_complete_matrix(list(eval_mod.MODES), None, 1, "history") is False
