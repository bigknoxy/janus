"""Repo map: the compact, signature-only overview System 1 sees.

Format is line-oriented: "<relative/path> <flattened skeleton signatures>".
Budget-aware: files are prioritized shallow-first, and the whole map is
capped so it fits inside the English checkpoint's state budget.
"""

import os
import re
from pathlib import Path

from janus.context.ast_pruner import SOURCE_EXTS, language_for_path, skeleton

DEFAULT_IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    "dist", "build", ".hypothesis", ".ruff_cache", ".mypy_cache",
})
_DEFAULT_IGNORES = DEFAULT_IGNORED_DIRS
# (resolved path, mtime_ns, size, language) -> flattened signature line body.
# mtime+size invalidates on edits; no source is retained, only the compact
# map fragment.
_SIGNATURE_CACHE: dict[tuple[str, int, int, str], str] = {}
_BINDING_FUNCTION_RE = re.compile(r"=\s*(?:async\s+)?function\b")


def repo_map(root: str, max_chars: int = 6_000, exts: set[str] | None = None) -> str:
    """Walk `root` and render a compact map. Defaults to Python + JavaScript."""
    exts = exts or set(SOURCE_EXTS)
    base = Path(root)
    lines: list[str] = []
    budget = max_chars

    candidates: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORED_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.suffix in exts:
                candidates.append(p)

    # Source before tests, shallow first — modules carry the intent
    # signal; test files are noise for targeting (live probe 2026-09-24:
    # test-file fragments exhausted the budget before source appeared).
    def _rank(p: Path) -> tuple[int, int, str]:
        rel = p.relative_to(base)
        is_test = any(
            part.startswith(("test", "tests")) or part.startswith("test_")
            for part in rel.parts
        ) or p.name.startswith("test_")
        return (int(is_test), len(rel.parts), p.name)

    candidates.sort(key=_rank)

    for path in candidates:
        rel = str(path.relative_to(base))
        lang = language_for_path(str(path)) or "python"
        try:
            st = path.stat()
            cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size, lang)
        except OSError:
            continue
        sig = _SIGNATURE_CACHE.get(cache_key)
        if sig is None:
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            sig = _flatten(skeleton(source, lang), lang)
            if len(_SIGNATURE_CACHE) > 2048:
                _SIGNATURE_CACHE.clear()
            _SIGNATURE_CACHE[cache_key] = sig
        line = f"{rel} {sig}"[:240]
        if len(line) > budget:
            break
        lines.append(line)
        budget -= len(line) + 1
    return "\n".join(lines)


def _flatten(skel: str, language: str = "python") -> str:
    """Collapse a skeleton to structural one-liners: defs, classes, imports
    only. Anything else is noise for the S1 head budget."""
    js_prefixes = (
        "function ",
        "function* ",
        "async function ",
        "async function* ",
        "class ",
        "export function ",
        "export function* ",
        "export async function ",
        "export async function* ",
        "export default function ",
        "export default function* ",
        "export default async function ",
        "export default async function* ",
        "export class ",
        "export default class ",
    )
    js_bindings = (
        "const ",
        "let ",
        "var ",
        "export const ",
        "export let ",
        "export var ",
    )
    frags = []
    for ln in skel.splitlines():
        s = ln.strip()
        is_python = s.startswith(("def ", "class ", "async def ", "import ", "from "))
        is_js = language == "javascript" and (
            s.startswith(js_prefixes)
            or (
                s.startswith(js_bindings)
                and ("=>" in s or _BINDING_FUNCTION_RE.search(s) is not None)
            )
        )
        if is_python or is_js:
            if language == "javascript" and "=>" in s and len(s) > 80:
                arrow = s.index("=>") + 2
                frags.append(s[: min(max(80, arrow), 120)])
            else:
                frags.append(s[:80])
    return " | ".join(frags)[:240]
