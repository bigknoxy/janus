"""Subprocess verification: run the project's test/lint command, bounded by
a hard timeout, always returning a typed VerificationResult (never raising
for a failing command — failure IS the data)."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

from janus.context.repo_map import DEFAULT_IGNORED_DIRS
from janus.core.config import JanusSettings
from janus.core.types import VerificationResult


def _is_test_filename(name: str) -> bool:
    stem = Path(name).stem
    return (
        stem.startswith("test_")
        or stem.endswith("_test")
        or stem.endswith(".test")
        or stem.endswith(".spec")
    )


def _derive_test_files(cwd: str, changed_files: list[str]) -> list[str]:
    """Deterministically derive existing test files from patched files."""
    root = Path(cwd)
    if not root.is_dir():
        return []
    wanted: set[str] = set()
    include: set[str] = set()
    for rel in changed_files:
        if not rel:
            continue
        path = Path(rel)
        name = path.name
        stem = path.stem
        suffix = path.suffix
        if _is_test_filename(name):
            include.add(path.as_posix())
        if suffix == ".py":
            wanted.update({f"test_{stem}.py", f"{stem}_test.py"})
        else:
            base = stem
            if base.endswith((".test", ".spec")):
                base = base.rsplit(".", 1)[0]
            wanted.update(
                {
                    f"test_{base}{suffix}",
                    f"{base}_test{suffix}",
                    f"{base}.test{suffix}",
                    f"{base}.spec{suffix}",
                }
            )

    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORED_DIRS)
        for fname in filenames:
            if fname in wanted:
                found.add((Path(dirpath) / fname).relative_to(root).as_posix())
    for rel in include:
        if (root / rel).is_file():
            found.add(rel)
    return sorted(found)


def _is_pytest_command(tokens: list[str]) -> bool:
    if not tokens:
        return False
    # Compound shell commands are left exactly as configured.
    if any(
        any(op in tok for op in ("&&", "||", ";", "|", ">", "<", "`"))
        for tok in tokens
    ):
        return False
    if Path(tokens[0]).name == "pytest":
        return True
    return "pytest" in tokens and "-m" in tokens


def _has_explicit_test_path(tokens: list[str]) -> bool:
    skip_next = False
    value_opts = {
        "-k", "-m", "-c", "-p", "-o", "--rootdir", "--confcutdir",
        "--ignore", "--ignore-glob", "--maxfail",
    }
    for idx, tok in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        if tok in value_opts:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        if idx == 0 and (
            Path(tok).name == "pytest" or Path(tok).name.startswith("python")
        ):
            continue
        return True
    return False


class VerificationRunner:
    def __init__(self, settings: JanusSettings | None = None) -> None:
        self._settings = settings or JanusSettings()

    def run(
        self,
        cwd: str,
        command: str | None = None,
        changed_files: list[str] | None = None,
        patched_files: list[str] | None = None,
    ) -> VerificationResult:
        cmd = command or self._settings.verify_command
        files = changed_files if changed_files is not None else patched_files
        # A bare `pytest` resolves against the inherited PATH, which misses a
        # venv-installed janus (the venv's bin/ is not on PATH unless the
        # caller activated it — measured in real use, 2026-10-02). Route it
        # through the interpreter janus itself runs under.
        tokens = cmd.split()
        if tokens and tokens[0] == "pytest":
            cmd = f"'{sys.executable}' -m {cmd}"
        if files and getattr(self._settings, "verify_targeted", True):
            derived = _derive_test_files(cwd, files)
            tokens = shlex.split(cmd) if cmd.strip() else []
            if derived and _is_pytest_command(tokens) and not _has_explicit_test_path(tokens):
                quoted = " ".join(shlex.quote(rel) for rel in derived)
                cmd = f"{cmd} {quoted}"
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self._settings.verify_timeout_s,
            )
        except subprocess.TimeoutExpired as e:
            return VerificationResult(
                passed=False,
                exit_code=-1,
                stdout=(e.stdout or "") if isinstance(e.stdout, str) else "",
                stderr=f"verification timed out after {self._settings.verify_timeout_s}s",
            )
        return VerificationResult(
            passed=proc.returncode == 0,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
