"""Patch engine edge cases: invalid inputs, ambiguity, fencing, AST anchors."""


import pytest

from janus.core.types import PatchBlock
from janus.patcher.engine import (
    PatchApplicationError,
    _code_slices,
    _defined_symbol_names,
    apply_patch,
)


def test_apply_patch_rejects_wrong_types():
    patch = PatchBlock(file_path="f.py", search_block="x", replace_block="y")
    with pytest.raises(PatchApplicationError, match="content must be str"):
        apply_patch(123, patch)  # type: ignore[arg-type]
    with pytest.raises(PatchApplicationError, match="patch must be PatchBlock"):
        apply_patch("x", "not a patch")  # type: ignore[arg-type]


def test_normalized_ambiguity_is_not_escalated_to_ast():
    content = "  a\n  b\n    a\n    b\n"
    patch = PatchBlock(file_path="f.py", search_block="\ta\n\tb", replace_block="c")
    with pytest.raises(PatchApplicationError, match="ambiguous"):
        apply_patch(content, patch)


def test_code_slices_strips_closed_and_open_fences():
    assert _code_slices("```python\ndef f():\n    pass\n```") == "def f():\n    pass"
    assert _code_slices("```\nfoo") == "foo"


def test_ast_anchor_symbol_mismatch():
    content = "def old():\n    return 1\n"
    patch = PatchBlock(
        file_path="mod.py",
        search_block="def a():\nreturn 1",
        replace_block="def b():\n    return 2",
    )
    with pytest.raises(PatchApplicationError, match="symbol mismatch"):
        apply_patch(content, patch)


def test_defined_symbol_names_unknown_language_and_decorator():
    assert _defined_symbol_names("def f():\n    pass", "cobol") == []
    names = _defined_symbol_names("@dec\ndef f():\n    return 1\n", "python")
    assert names == ["f"]
