"""#110 falsifiers: one-parse symbol enumeration and linear hot paths."""

import time

from janus.core.types import PatchBlock
from janus.patcher.engine import apply_patch
from janus.patcher.parser import parse_patches

SAMPLE = '''import os


def helper(x):
    return x + 1


@decorator
def calculate_tax(amount, rate=0.2):
    return amount * (1 + rate)


class Order:
    def total(self):
        return calculate_tax(1)
'''


def test_symbol_entries_single_parse_and_matches_extract(monkeypatch):
    from janus.context import ast_pruner

    names = ast_pruner.symbol_names(SAMPLE)
    expected = [(n, ast_pruner.extract_symbol(SAMPLE, n)) for n in names]
    calls: list[str] = []
    original = ast_pruner._parse

    def spy(source, language="python"):
        calls.append(language)
        return original(source, language)

    monkeypatch.setattr(ast_pruner, "_parse", spy)
    entries = ast_pruner.symbol_entries(SAMPLE)
    assert entries == expected
    assert calls == ["python"]


def test_symbol_entries_javascript_matches_extract():
    from janus.context.ast_pruner import extract_symbol, symbol_entries

    js = "export function f(x) { return x; }\nconst g = (y) => y + 1;\n"
    entries = symbol_entries(js, "javascript")
    assert {name for name, _ in entries} == {"f", "g"}
    for name, text in entries:
        assert text == extract_symbol(js, name, "javascript")


def test_orchestrator_big_file_collect_parses_once(tmp_path, monkeypatch):
    from janus.context import ast_pruner
    from janus.core.config import JanusSettings
    from janus.core.orchestrator import PipelineOrchestrator
    from janus.core.types import IntentType, System1Decision

    body = "    x = 1\n" * 900
    (tmp_path / "mod.py").write_text(
        f"def broken():\n{body}    return 1\n\n\ndef filler():\n{body}    return 2\n"
    )
    calls: list[str] = []
    original = ast_pruner._parse

    def spy(source, language="python"):
        calls.append(language)
        return original(source, language)

    monkeypatch.setattr(ast_pruner, "_parse", spy)
    orch = PipelineOrchestrator(
        s1=_NoopS1(), s2=_NoopS2(), settings=JanusSettings()
    )
    decision = System1Decision(
        intent=IntentType.CODE_MODIFICATION,
        confidence=0.99,
        target_files=["mod.py"],
        micro_instruction="fix mod.py: it returns one item too few",
        requires_s2=True,
    )
    slices = orch._collect_slices(decision, str(tmp_path))
    assert "mod.py" in slices
    assert len(calls) == 1


class _NoopS1:
    def evaluate(self, prompt, repo):
        raise AssertionError

    def rank_patches(self, instruction, candidates):
        return list(range(len(candidates)))


class _NoopS2:
    def generate_patch(self, prompt, temperature=None):
        raise AssertionError


def test_parse_patches_large_input_is_linear():
    text = "\n".join(f"file: f{i}.py" for i in range(6000))
    start = time.perf_counter()
    assert parse_patches(text) == []
    elapsed = time.perf_counter() - start
    assert elapsed < 0.75, f"parse_patches large input took {elapsed:.3f}s"


def test_normalized_matching_large_input_is_linear():
    file_lines = ["    x = 1"] * 20_000
    content = "\n".join(file_lines) + "\n"
    search = "\n".join(["x = 1"] * 399 + ["x = 2"])
    patch = PatchBlock(file_path="f.py", search_block=search, replace_block="y = 2")
    start = time.perf_counter()
    try:
        apply_patch(content, patch)
    except Exception as exc:  # must be the clean not-found rejection
        assert "not found" in str(exc) or "AST" in str(exc)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.25, f"normalized match took {elapsed:.3f}s"


def test_normalized_matching_still_finds_match():
    content = "def f():\n    a = 1\n    b = 2\n    return a + b\n"
    patch = PatchBlock(
        file_path="f.py",
        search_block="a = 1\n            b = 2",
        replace_block="    a = 10\n    b = 20",
    )
    out = apply_patch(content, patch)
    assert "a = 10" in out and "b = 20" in out and "return a + b" in out
