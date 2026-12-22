"""Falsifiers for docs/config drift and the dead-code cleanup (#115)."""

import ast
import sys
from pathlib import Path

from janus.core.config import JanusSettings

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "CONFIGURATION.md"


def _doc_rows() -> dict[str, tuple[str, str]]:
    rows: dict[str, tuple[str, str]] = {}
    for line in DOC.read_text().splitlines():
        if not line.startswith("| `JANUS_"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        env = cells[0].strip("`")
        default = cells[1].strip("`")
        rows[env] = (default, cells[2])
    return rows


def test_every_settings_field_is_documented_with_runtime_default():
    docs = _doc_rows()
    fields = JanusSettings.model_fields
    expected_envs = {f"JANUS_{name.upper()}" for name in fields}
    assert set(docs) == expected_envs, (
        f"docs/env drift: missing={expected_envs - set(docs)}, "
        f"extra={set(docs) - expected_envs}"
    )
    for name, field in fields.items():
        env = f"JANUS_{name.upper()}"
        documented, _ = docs[env]
        default = field.default
        if isinstance(default, bool):
            assert documented.lower() == str(default).lower(), (
                f"{env}: docs say {documented!r}, runtime default is {default!r}"
            )
        elif isinstance(default, str):
            expected = default if default else "_(empty)_"
            assert documented == expected, (
                f"{env}: docs say {documented!r}, runtime default is {expected!r}"
            )
        elif isinstance(default, (int, float)):
            assert float(documented) == float(default), (
                f"{env}: docs say {documented!r}, runtime default is {default!r}"
            )
        else:
            raise AssertionError(f"unexpected default type for {env}: {default!r}")


def test_unused_s1_preload_and_device_removed():
    fields = JanusSettings.model_fields
    assert "s1_preload" not in fields, "unused s1_preload still exposed in config"
    assert "s1_device" not in fields, "unused s1_device still exposed in config"


def test_cli_backend_docs_match_runtime_env_behavior(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    import janus.cli as cli
    from janus.system1.mock_engine import MockDecisionEngine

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
    text = DOC.read_text()
    assert "JANUS_S1_BACKEND" in text
    assert "--s1-backend" in text
    assert "#98" not in text


def test_dead_code_symbols_removed():
    from janus.system1 import laya_engine

    assert not hasattr(laya_engine, "_SYMBOL_DEF")

    sys.path.insert(0, str(ROOT / "dev"))
    try:
        import build_finetune_corpus

        assert not hasattr(build_finetune_corpus, "mode_outcome_to_label")
    finally:
        sys.path.remove(str(ROOT / "dev"))

    tree = ast.parse((ROOT / "dev" / "mine_history.py").read_text())
    discarded_tree_files = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "tree_files"
    ]
    assert not discarded_tree_files, (
        f"discarded tree_files() calls remain at lines {discarded_tree_files}"
    )
