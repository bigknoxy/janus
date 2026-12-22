"""Tree-sitter based AST extraction — the context diet for System 2.

Language-agnostic shared path; per-language specifics live in small
LangSpec registrations. Python and JavaScript ship registered; other
grammars (TS, Go) plug in via register_language() with no changes here.

Two operations:

  extract_symbol(source, symbol)  -> the exact code slice for a function or
                                     class (by name), decorators included,
                                     or None if not found.
  skeleton(source)                -> the file with every symbol body replaced
                                     by `...`, keeping signatures, imports,
                                     and assignments. System 1's eyes.

Contract: NEVER raises on arbitrary source text. Tree-sitter is
error-tolerant — malformed input yields no extraction / a best-effort
skeleton.
"""

import re
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tree_sitter import Language, Node, Parser


@dataclass(frozen=True)
class LangSpec:
    language: Language
    symbol_kinds: frozenset[str]
    # Wrappers that should be unwrapped to find the symbol, keeping the
    # outer span (e.g. Python's decorated_definition).
    wrapper_kinds: frozenset[str] = field(default_factory=frozenset)
    wrapper_field: str = "definition"
    body_field: str = "body"
    # Extra acceptance check per node (e.g. arrow-bearing declarators).
    is_symbol: Callable[[Node], bool] = lambda _n: True
    body_open: str = "..."  # inserted where the body was


_PARSERS: dict[str, Parser] = {}
_SPECS: dict[str, LangSpec] = {}

_LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".jsx": "javascript",
    ".ts": "javascript",
}
SOURCE_EXTS = frozenset(_LANGUAGE_BY_SUFFIX)

_DEFINITION_RE = re.compile(
    r"(?<![\w$])(?:def|class|(?:async\s+)?function\s*\*?)\s+([A-Za-z_$][\w$]*)"
)
_BINDING_RE = re.compile(
    r"(?<![\w$])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
    r"(?:(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
    r"|(?:async\s+)?function\b)"
)


def language_for_path(path: str) -> str | None:
    """Single owner for path suffix -> registered language name."""
    return _LANGUAGE_BY_SUFFIX.get(Path(path).suffix.lower())


def definition_names(text: str) -> list[str]:
    """Symbol names declared in a signature line (Python or JavaScript)."""
    names = [m.group(1) for m in _DEFINITION_RE.finditer(text)]
    names.extend(m.group(1) for m in _BINDING_RE.finditer(text))
    return names
# Parsed trees keyed by exact (language, source) content. Content is part of
# the key, so a cache hit can never be stale; the LRU bound keeps memory flat.
_TREE_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_TREE_CACHE_MAX = 64


def register_language(name: str, spec: LangSpec) -> None:
    _SPECS[name] = spec
    _PARSERS[name] = Parser(spec.language)


def registered_languages() -> list[str]:
    return sorted(_SPECS)


def _spec(language: str) -> LangSpec:
    if language not in _SPECS:
        raise ValueError(
            f"unknown language {language!r}; registered: {registered_languages()}"
        )
    return _SPECS[language]


def _parse(source: str, language: str) -> Node:
    key = (language, source)
    tree = _TREE_CACHE.get(key)
    if tree is not None:
        _TREE_CACHE.move_to_end(key)
        return tree.root_node
    tree = _PARSERS[language].parse(source.encode("utf-8", errors="replace"))
    _TREE_CACHE[key] = tree
    if len(_TREE_CACHE) > _TREE_CACHE_MAX:
        _TREE_CACHE.popitem(last=False)
    return tree.root_node


def _node_text(source: str, node: Node) -> str:
    raw = source.encode("utf-8", errors="replace")
    return raw[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _unwrap(spec: LangSpec, node: Node) -> Node:
    if node.type in spec.wrapper_kinds:
        inner = node.child_by_field_name(spec.wrapper_field)
        if inner is not None:
            return inner
    return node


def _declaration_span(node: Node) -> Node:
    """Return the whole declaration statement for a var declarator symbol."""
    if node.type != "variable_declarator":
        return node
    cur = node
    while cur.parent is not None and cur.parent.type in {
        "lexical_declaration",
        "variable_declaration",
        "export_statement",
    }:
        cur = cur.parent
    return cur


def find_symbol_node(source: str, symbol: str, language: str = "python") -> Node | None:
    """Locate a definition named `symbol` (breadth-first, methods included).

    Wrapper nodes (decorators etc.) match by their inner symbol; the
    returned node spans the wrapper so decorators stay attached.
    """
    spec = _spec(language)
    queue = [_parse(source, language)]
    while queue:
        node = queue.pop(0)
        candidate = _unwrap(spec, node)
        if candidate.type in spec.symbol_kinds and spec.is_symbol(candidate):
            name = candidate.child_by_field_name("name")
            if name is not None and _node_text(source, name) == symbol:
                return _declaration_span(node)
        queue.extend(node.children)
    return None


def extract_symbol(source: str, symbol: str, language: str = "python") -> str | None:
    """Return the exact source slice for `symbol` (wrappers included)."""
    if not isinstance(source, str) or not symbol:
        return None
    node = find_symbol_node(source, symbol, language)
    if node is None:
        return None
    return _node_text(source, node)


def symbol_entries(source: str, language: str = "python") -> list[tuple[str, str]]:
    """One-parse enumeration of (symbol name, exact source slice).

    Slices include wrapper spans (decorators / exports), matching
    extract_symbol. Names keep the legacy symbol_names order; the slice for a
    duplicated name is the first breadth-first definition, matching
    find_symbol_node/extract_symbol.
    """
    if language not in _PARSERS or not isinstance(source, str):
        return []
    spec = _SPECS[language]
    root = _parse(source, language)
    raw = source.encode("utf-8", errors="replace")

    def _name_and_node(node: Node) -> tuple[str, Node] | None:
        cand = _unwrap(spec, node)
        if cand.type in spec.symbol_kinds and spec.is_symbol(cand):
            nm = cand.child_by_field_name("name")
            if nm is not None:
                name = raw[nm.start_byte : nm.end_byte].decode(
                    "utf-8", errors="replace"
                )
                return name, _declaration_span(node)
        return None

    first_slice: dict[str, str] = {}
    queue: deque[Node] = deque([root])
    while queue:
        node = queue.popleft()
        found = _name_and_node(node)
        if found is not None:
            name, outer = found
            if name not in first_slice:
                first_slice[name] = raw[outer.start_byte : outer.end_byte].decode(
                    "utf-8", errors="replace"
                )
        queue.extend(node.children)

    names: list[str] = []
    stack = [root]
    while stack:
        node = stack.pop()
        found = _name_and_node(node)
        if found is not None:
            name = found[0]
            if name not in names:
                names.append(name)
        stack.extend(node.children)
    return [(n, first_slice[n]) for n in names if n in first_slice]


def symbol_names(source: str, language: str = "python") -> list[str]:
    """All function/class names defined in source (deduped, stable order)."""
    return [name for name, _slice in symbol_entries(source, language)]


def mentioned_symbol_names(prompt: str, names: list[str]) -> list[str]:
    """Filter names to those named verbatim in the prompt (word-boundary)."""
    import re

    return [
        name
        for name in names
        if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", prompt)
    ]


def mentioned_symbol_entries(
    prompt: str, source: str, language: str = "python"
) -> list[tuple[str, str]]:
    """(name, slice) pairs for symbols named verbatim in the prompt."""
    return [
        (name, text)
        for name, text in symbol_entries(source, language)
        if mentioned_symbol_names(prompt, [name])
    ]


def mentioned_symbols(prompt: str, source: str, language: str = "python") -> list[str]:
    """Symbols defined in `source` that are named verbatim in the prompt.

    Word-boundary match — 'tax' must not pin 'tax_rate'."""
    return [name for name, _slice in mentioned_symbol_entries(prompt, source, language)]


def skeleton(source: str, language: str = "python") -> str:
    """Signature-only rendering: every top-level symbol body -> `...`.

    Best-effort on malformed input; never raises.
    """
    if not isinstance(source, str):
        return ""
    spec = _spec(language)
    root = _parse(source, language)
    src_lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    keep: list[str] = []

    cursor_row = 0
    for child in root.children:
        symbol_node = _unwrap(spec, child)
        if symbol_node.type in spec.symbol_kinds and spec.is_symbol(symbol_node):
            keep.extend(src_lines[cursor_row : child.start_point[0]])
            header_start = child.start_point[0]
            body = symbol_node.child_by_field_name(spec.body_field)
            if body is None:
                keep.append(src_lines[header_start])
            else:
                body_row = body.start_point[0]
                for r in range(header_start, body_row):
                    keep.append(src_lines[r])
                header_part = src_lines[body_row][: body.start_point[1]]
                indent = " " * (child.start_point[1] + 4)
                keep.append(header_part)
                keep.append(f"{indent}{spec.body_open}")
            cursor_row = child.end_point[0] + 1

    keep.extend(src_lines[cursor_row:])
    result = "\n".join(keep)
    return result.rstrip("\n") + ("\n" if source.endswith("\n") else "")


# --- shipped registrations -----------------------------------------------


def _register_python() -> None:
    import tree_sitter_python as tspython

    register_language(
        "python",
        LangSpec(
            language=Language(tspython.language()),
            symbol_kinds=frozenset({"function_definition", "class_definition"}),
            wrapper_kinds=frozenset({"decorated_definition"}),
        ),
    )


def _is_arrow_declarator(node: Node) -> bool:
    return any(
        c.type in {"arrow_function", "function_expression", "generator_function"}
        for c in node.children
    )


def _register_javascript() -> None:
    import tree_sitter_javascript as tsjavascript

    register_language(
        "javascript",
        LangSpec(
            language=Language(tsjavascript.language()),
            symbol_kinds=frozenset(
                {
                    "function_declaration",
                    "class_declaration",
                    "method_definition",
                    "generator_function_declaration",
                    "variable_declarator",  # arrow/const-fn; filtered by is_symbol
                }
            ),
            wrapper_kinds=frozenset({"export_statement"}),
            wrapper_field="declaration",
            is_symbol=lambda n: (
                n.type != "variable_declarator" or _is_arrow_declarator(n)
            ),
            body_open="{ ... }",
        ),
    )


_register_python()
_register_javascript()
