"""Small coverage edges across governor, patch ranker, and AST pruner."""

import builtins

from janus.context.ast_pruner import skeleton, symbol_names
from janus.core.governor import _proc_loadavg
from janus.system1.patch_ranker import rank_questions


def test_proc_loadavg_swallows_open_and_parse_errors(monkeypatch):
    def broken_open(*args, **kwargs):
        raise OSError("no proc")

    monkeypatch.setattr(builtins, "open", broken_open)
    assert _proc_loadavg() is None

    class BadFile:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return "not-a-float"

    monkeypatch.setattr(builtins, "open", lambda *a, **k: BadFile())
    assert _proc_loadavg() is None


def test_rank_questions_names_each_candidate():
    questions = rank_questions(["a" * 600, "b"])
    assert set(questions) == {"patch:0", "patch:1"}
    assert "Candidate 0:" in questions["patch:0"]["instructions"]
    assert "a" * 501 not in questions["patch:0"]["instructions"]


def test_ast_pruner_unknown_language_and_non_string():
    assert symbol_names("def f():\n    pass\n", language="cobol") == []
    assert skeleton(None) == ""  # type: ignore[arg-type]
