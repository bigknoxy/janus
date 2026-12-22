"""CI hygiene falsifiers: workflow pins, coverage gate, and type-check step."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _workflow_files() -> list[Path]:
    return sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def test_all_remote_uses_are_sha_pinned():
    """Third-party actions and reusable workflows must be immutable refs."""
    uses_re = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
    unpinned: list[str] = []
    for wf in _workflow_files():
        for ref in uses_re.findall(wf.read_text()):
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            if "@" not in ref:
                unpinned.append(f"{wf.name}: {ref} (no ref)")
                continue
            _, version = ref.rsplit("@", 1)
            if not re.fullmatch(r"[0-9a-f]{40}", version):
                unpinned.append(f"{wf.name}: {ref}")
    assert not unpinned, f"mutable workflow refs: {unpinned}"


def test_security_top_level_permissions_stay_minimal():
    text = (ROOT / ".github" / "workflows" / "security.yml").read_text()
    head = text.split("\njobs:", 1)[0]
    assert "\npermissions:\n" in head
    perms = head.split("\npermissions:\n", 1)[1]
    assert "write" not in perms
    assert perms.strip() == "contents: read"


def test_pytest_config_measures_all_janus_modules():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    addopts = cfg["tool"]["pytest"]["ini_options"]["addopts"]
    args = addopts.split() if isinstance(addopts, str) else addopts
    assert "--cov=janus" in args, f"coverage must cover all janus modules, got: {args}"
    assert "--cov-fail-under=90" in args


def test_ci_runs_ruff_pytest_and_a_type_checker():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "ruff check src tests dev" in text
    assert "pytest -q" in text
    assert re.search(
        r"^\s*run:\s*(?:mypy|pyright)\b", text, re.MULTILINE
    ), "CI must execute a type checker"
