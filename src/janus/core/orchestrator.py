"""PipelineOrchestrator — wires the tiers into one loop (DIP: interfaces
injected, never constructed here).

CODE_MODIFICATION pipeline:
  S1 decide → prune AST slices → S2 generate → parse → apply →
  write → verify → on failure: triage → ONE repair attempt →
  on final failure: restore original files byte-for-byte (restore-parity).

Escalation and non-modification intents return immediately without any
generative inference.
"""

import contextlib
import inspect
import os
import re
import shlex
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from janus.context.ast_pruner import (
    extract_symbol,
    language_for_path,
    mentioned_symbol_names,
    symbol_entries,
    symbol_names,
)
from janus.core.config import JanusSettings
from janus.core.governor import LoadGovernor, LoadSaturatedError
from janus.core.types import (
    IntentType,
    PatchBlock,
    System1Decision,
    VerificationResult,
)
from janus.patcher.engine import PatchApplicationError, apply_all
from janus.patcher.parser import PatchParseError, parse_patches
from janus.system1.base import DecisionEngineProtocol
from janus.system2.base import GenerativeEngineProtocol
from janus.system2.client import GenerationError, candidate_temperature
from janus.system2.prompt_templates import build_user_prompt
from janus.verification.runner import VerificationRunner
from janus.verification.triage import triage_failure

# Locations that no S2 patch may ever write to, even when a target or slice
# points at them. Model output is untrusted BY DESIGN.
_SENSITIVE_PARTS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "node_modules",
        ".github",
    }
)

# Files/directories that are verification inputs: changing them could make a
# failing suite pass without fixing the code under test.
_VERIFICATION_DIRS = frozenset({"tests", "__tests__", "test"})
_VERIFICATION_FILES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
        "setup.py",
        "noxfile.py",
        "sitecustomize.py",
        "usercustomize.py",
    }
)


def _safe_path(repo_root: str, rel: str) -> Path:
    """Resolve a patch/slice target and refuse escapes from the repo.

    P0-1 (audit 2026-09-24): model output is untrusted BY DESIGN; the
    write path must enforce that belief.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise PatchApplicationError(f"malformed target path: {rel!r}")
    if Path(rel).is_absolute():
        raise PatchApplicationError(f"absolute target path refused: {rel!r}")
    root = Path(repo_root).resolve()
    try:
        resolved = (root / rel).resolve()
    except (OSError, ValueError) as e:
        raise PatchApplicationError(f"malformed target path: {rel!r}") from e
    if resolved != root and root not in resolved.parents:
        raise PatchApplicationError(f"path escapes repo root: {rel!r}")
    return resolved


def _is_sensitive_part(part: str) -> bool:
    lowered = part.lower()
    return (
        lowered in _SENSITIVE_PARTS
        or lowered.startswith(".env.")
        or lowered == ".envrc"
    )


def _is_sensitive_path(rel: str, resolved: Path, root: Path) -> bool:
    parts = list(Path(rel).parts) + list(resolved.relative_to(root).parts)
    return any(_is_sensitive_part(part) for part in parts)


def _is_verification_input(rel: str) -> bool:
    path = Path(rel)
    parts = [part.lower() for part in path.parts]
    name = path.name.lower()
    if any(part in _VERIFICATION_DIRS for part in parts):
        return True
    if name in _VERIFICATION_FILES or name.startswith("requirements"):
        return True
    if name.endswith(".pth"):
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith(".test.js")
        or name.endswith(".spec.js")
        or name.endswith(".test.ts")
        or name.endswith(".spec.ts")
    )


def _walk_repo_files(repo_root: str) -> list[str]:
    root = Path(repo_root).resolve()
    rels: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if not _is_sensitive_part(name)
        )
        for name in sorted(filenames):
            full = Path(dirpath) / name
            rels.append(full.relative_to(root).as_posix())
    return rels


def _command_path_candidates(token: str) -> list[str]:
    """Extract bare and option-attached path operands from one shell token."""
    candidates: list[str] = []
    for piece in re.split(r"[|&;<>()]", token):
        piece = piece.strip().strip("'\"")
        if not piece:
            continue
        if piece.startswith("-"):
            if "=" in piece:
                value = piece.split("=", 1)[1].strip().strip("'\"")
                if value:
                    candidates.append(value)
            elif not piece.startswith("--") and len(piece) > 2:
                candidates.append(piece[2:])
        else:
            candidates.append(piece)
    return candidates


def _command_referenced_paths(repo_root: str, verify_command: str) -> set[str]:
    root = Path(repo_root).resolve()
    try:
        tokens = shlex.split(verify_command)
    except ValueError:
        tokens = verify_command.split()
    refs: set[str] = set()
    all_files = _walk_repo_files(repo_root)
    for token in tokens:
        for stripped in _command_path_candidates(token):
            try:
                candidate = (root / stripped).resolve()
                rel = candidate.relative_to(root)
            except (OSError, ValueError):
                continue
            rel_posix = rel.as_posix()
            if candidate.is_dir():
                prefix = "" if rel_posix == "." else rel_posix.rstrip("/") + "/"
                refs.update(
                    f for f in all_files if f == rel_posix or f.startswith(prefix)
                )
            elif candidate.is_file():
                refs.add(rel_posix)
    return refs


def _snapshot_verification_inputs(
    repo_root: str,
    verify_command: str,
    writable: set[str] | None = None,
) -> dict[str, bytes]:
    """Hash/bytes snapshot of tests, conftest, config and verify inputs."""
    root = Path(repo_root).resolve()
    writable = writable or set()
    command_refs = _command_referenced_paths(repo_root, verify_command)
    snapshot: dict[str, bytes] = {}
    for rel in _walk_repo_files(repo_root):
        if any(_is_sensitive_part(part) for part in Path(rel).parts):
            continue
        protected = _is_verification_input(rel) or (
            rel in command_refs and rel not in writable
        )
        if not protected:
            continue
        try:
            snapshot[rel] = (root / rel).read_bytes()
        except OSError:
            continue
    return snapshot


def _verification_inputs_unchanged(
    snapshot: dict[str, bytes],
    repo_root: str,
    verify_command: str,
    writable: set[str] | None = None,
) -> bool:
    return (
        _snapshot_verification_inputs(repo_root, verify_command, writable)
        == snapshot
    )


def _entry_path(repo_root: str, rel: str) -> Path:
    """Resolve a repo entry's parent without following the entry's final symlink."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise PatchApplicationError(f"malformed target path: {rel!r}")
    if Path(rel).is_absolute():
        raise PatchApplicationError(f"absolute target path refused: {rel!r}")
    root = Path(repo_root).resolve()
    try:
        parent = (root / rel).parent.resolve()
    except (OSError, ValueError) as e:
        raise PatchApplicationError(f"malformed target path: {rel!r}") from e
    if parent != root and root not in parent.parents:
        raise PatchApplicationError(f"path escapes repo root: {rel!r}")
    return parent / Path(rel).name


def _restore_verification_inputs(
    snapshot: dict[str, bytes],
    repo_root: str,
    verify_command: str,
    writable: set[str] | None = None,
) -> list[str]:
    """Restore tampered verification inputs, returning paths that failed."""
    failures: list[str] = []
    try:
        current = _snapshot_verification_inputs(repo_root, verify_command, writable)
    except Exception:  # noqa: BLE001 - restoration must still attempt the snapshot
        current = {}
    for rel in current:
        if rel not in snapshot:
            try:
                entry = _entry_path(repo_root, rel)
                if entry.is_symlink() or entry.is_file():
                    entry.unlink(missing_ok=True)
                elif entry.exists():
                    raise IsADirectoryError(rel)
            except (OSError, PatchApplicationError):
                failures.append(rel)
    for rel, data in snapshot.items():
        try:
            entry = _entry_path(repo_root, rel)
            if entry.is_symlink():
                entry.unlink()
            if entry.is_dir():
                raise IsADirectoryError(rel)
            if not entry.exists() or entry.read_bytes() != data:
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_bytes(data)
        except (OSError, PatchApplicationError):
            if rel not in failures:
                failures.append(rel)
    return failures


def _atomic_write(path: Path, content: str) -> None:
    """Write via a sibling temp file + os.replace so no partial file exists.

    Preserves the existing file's permission bits; new files get the normal
    umask-respecting creation mode rather than mkstemp's 0600.
    """
    existing_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    if existing_mode is None:
        mask = os.umask(0)
        os.umask(mask)
        target_mode = 0o666 & ~mask
    else:
        target_mode = existing_mode
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.chmod(tmp_name, target_mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _verify_module_shadow_names(verify_command: str) -> set[str]:
    """Module names an S2-created file could shadow for the verify command."""
    try:
        tokens = shlex.split(verify_command)
    except ValueError:
        tokens = verify_command.split()
    names: set[str] = set()
    if tokens and Path(tokens[0]).name == "pytest":
        names.update({"pytest", "_pytest"})
    for idx, token in enumerate(tokens):
        if token == "-m" and idx + 1 < len(tokens):
            names.add(tokens[idx + 1].split(".")[0])
    return {name for name in names if name.isidentifier()}


def _is_verifier_shadow(rel: str, verify_command: str) -> bool:
    path = Path(rel)
    stems: set[str] = set()
    if path.suffix == ".py":
        stems.add(path.stem)
    if path.name == "__init__.py" and path.parent.name:
        stems.add(path.parent.name)
    return bool(stems & _verify_module_shadow_names(verify_command))


def _whole_slice_fallback(raw: str, slices: dict[str, str]) -> list[PatchBlock]:
    """A real qwen3-4b failure mode (harvested 2026-09-24): the model
    replies `file: <path>` + the full corrected slice with no markers.
    Deterministic rescue: if the text names exactly one sliced file, treat
    everything after the header as the replacement for the whole slice.
    Only whole-slice replacement — never a partial guess."""
    named = [rel for rel in slices if f"file: {rel}" in raw]
    if len(named) != 1:
        return []
    rel = named[0]
    body = raw.split(f"file: {rel}", 1)[1].strip()
    if body.startswith("```"):  # strip code fencing if present
        body_lines = body.splitlines()
        body = "\n".join(
            body_lines[1:-1] if body_lines[-1].startswith("```") else body_lines[1:]
        )
    if not body:
        return []
    lang = language_for_path(rel) or "python"
    parts: list[PatchBlock] = []
    names = symbol_names(slices[rel], lang)
    if len(names) > 1:
        for name in names:
            original = extract_symbol(slices[rel], name, lang)
            replacement = extract_symbol(body, name, lang)
            if original is None or replacement is None:
                return []
            parts.append(
                PatchBlock(
                    file_path=rel, search_block=original, replace_block=replacement
                )
            )
        return parts
    return [PatchBlock(file_path=rel, search_block=slices[rel], replace_block=body)]


class RunStatus(StrEnum):
    PATCHED_VERIFIED = "patched_verified"
    ESCALATE = "escalate"
    READ_ONLY = "read_only"
    DIRECT_ACTION = "direct_action"
    FAILED_ROLLED_BACK = "failed_rolled_back"
    ROLLBACK_INCOMPLETE = "rollback_incomplete"


class RunReport(BaseModel):
    status: RunStatus
    decision: System1Decision
    patches: list[PatchBlock] = Field(default_factory=list)
    verification: VerificationResult | None = None
    repair_note: str | None = None
    message: str = ""
    arbitration: dict | None = None  # JB-3: {candidates, chosen, scores} when S1 ranked


def _fit_slices(slices: dict[str, str], budget_chars: int = 40_000) -> dict[str, str]:
    """Cap the total slice context to the S2's prompt budget.

    Dogfood 2026-10-10: the no-gate ablation's repair prompt hit 16,805
    tokens against the llama-server's 16,384-token context → 400 Bad
    Request. Same failure class as the S1 decider's 2050-token limit —
    the context budget is a hard ceiling, so the slices' total must fit
    it with room for the system prompt and the generation. Per-file
    budget when over, head+tail kept so signatures and usage survive.
    """
    total = sum(len(v) for v in slices.values())
    if total <= budget_chars:
        return slices
    per_file = budget_chars // len(slices)
    fitted: dict[str, str] = {}
    for path, code in slices.items():
        if len(code) <= per_file:
            fitted[path] = code
        else:
            head = per_file * 3 // 4
            tail = per_file - head
            marker = "\n...[truncated for context budget]...\n"
            fitted[path] = code[:head] + marker + code[-tail:]
    return fitted


class PipelineOrchestrator:
    def __init__(
        self,
        s1: DecisionEngineProtocol,
        s2: GenerativeEngineProtocol,
        runner: VerificationRunner | None = None,
        settings: JanusSettings | None = None,
    ) -> None:
        self._s1 = s1
        self._s2 = s2
        self._settings = settings or JanusSettings()
        self._runner = runner or VerificationRunner(self._settings)

    def run(self, user_prompt: str, repo_root: str, repo_summary: str) -> RunReport:
        decision = self._s1.evaluate(user_prompt, repo_summary)

        if decision.intent == IntentType.UNCLEAR_ESCALATE:
            return RunReport(
                status=RunStatus.ESCALATE,
                decision=decision,
                message=(
                    f"confidence {decision.confidence:.2f} below threshold; "
                    "clarify the request"
                ),
            )
        if decision.intent == IntentType.EXPLANATION:
            return RunReport(status=RunStatus.READ_ONLY, decision=decision)
        if decision.intent == IntentType.DIRECT_ACTION:
            return RunReport(status=RunStatus.DIRECT_ACTION, decision=decision)

        return self.run_modify(decision, repo_root)

    def run_forced(self, decision: System1Decision, repo_root: str) -> RunReport:
        """Public API for executing a modification pipeline against a
        caller-supplied decision (e.g. after the human overrides an
        escalation). The decision is treated as authoritative — the gate
        has already had its say."""
        return self.run_modify(decision, repo_root)

    # ------------------------------------------------------------------

    def run_modify(self, decision: System1Decision, repo_root: str) -> RunReport:
        try:
            slices = self._collect_slices(decision, repo_root)
        except PatchApplicationError as e:
            return RunReport(
                status=RunStatus.ESCALATE,
                decision=decision,
                message=f"refusing target: {e}",
            )
        if not slices:
            return RunReport(
                status=RunStatus.ESCALATE,
                decision=decision,
                message="no matching symbols/files could be sliced; clarify targets",
            )
        slices = _fit_slices(slices)

        root = Path(repo_root).resolve()
        writable: set[str] = set()
        for rel in slices:
            try:
                writable.add(_safe_path(repo_root, rel).relative_to(root).as_posix())
            except (PatchApplicationError, ValueError):
                continue
        verification_snapshot = _snapshot_verification_inputs(
            repo_root, self._settings.verify_command, writable
        )

        originals: dict[str, str | None] = {}  # None = file did not exist
        original_modes: dict[str, int] = {}
        repair_note: str | None = None
        last_error = ""

        def _verification_tampered() -> tuple[bool, list[str]]:
            changed = not _verification_inputs_unchanged(
                verification_snapshot, repo_root, self._settings.verify_command, writable
            )
            if not changed:
                return False, []
            failures = _restore_verification_inputs(
                verification_snapshot,
                repo_root,
                self._settings.verify_command,
                writable,
            )
            return True, failures

        def _rollback_report(
            failures: list[str], clean_message: str, fail_prefix: str
        ) -> RunReport:
            if failures:
                return RunReport(
                    status=RunStatus.ROLLBACK_INCOMPLETE,
                    decision=decision,
                    repair_note=repair_note,
                    message=(
                        f"{fail_prefix}; rollback incomplete: {', '.join(failures)}"
                    ),
                )
            return RunReport(
                status=RunStatus.FAILED_ROLLED_BACK,
                decision=decision,
                repair_note=repair_note,
                message=clean_message,
            )

        def _tamper_report(verification_failures: list[str]) -> RunReport:
            restore_failures = self._restore(originals, repo_root, original_modes)
            failures = list(dict.fromkeys(verification_failures + restore_failures))
            return _rollback_report(
                failures,
                "verification inputs changed during S2; originals restored",
                "verification inputs changed during S2",
            )

        def _finish_failure(message: str, fail_prefix: str) -> RunReport:
            failures = self._restore(originals, repo_root, original_modes)
            return _rollback_report(failures, message, fail_prefix)

        for attempt in range(1 + self._settings.max_repair_attempts):
            if attempt > 0:
                # Every repair attempt starts from the original snapshot.
                failures = self._restore(originals, repo_root, original_modes)
                if failures:
                    return _rollback_report(
                        failures,
                        "",
                        "could not reset tree before repair attempt",
                    )
            prompt = build_user_prompt(
                decision.micro_instruction, slices, repair_note=repair_note
            )
            try:
                raw, arbitration = self._generate_and_rank(
                    prompt, decision.micro_instruction
                )
                patches = parse_patches(raw)
            except LoadSaturatedError as e:
                # backpressure timeout is an environment finding, not a
                # model failure: stop cleanly, nothing applied yet (P0-2)
                return _finish_failure(
                    f"load-saturated: {e}; originals restored",
                    f"load-saturated: {e}",
                )
            except (GenerationError, PatchParseError) as e:
                # Model-side failures are retry data. Everything else is a
                # bug in OUR code and must crash loudly (P0-3).
                tampered, failures = _verification_tampered()
                if tampered:
                    return _tamper_report(failures)
                last_error = f"{type(e).__name__}: {e}"
                repair_note = f"generation failed: {last_error}"
                continue
            tampered, failures = _verification_tampered()
            if tampered:
                return _tamper_report(failures)
            if not patches:
                patches = _whole_slice_fallback(raw, slices)
            if not patches:
                last_error = "model output contained no patch blocks"
                repair_note = (
                    "your previous reply had no valid "
                    "<<<<<<< SEARCH / ======= / >>>>>>> REPLACE blocks"
                )
                continue

            try:
                self._apply_and_write(
                    patches, repo_root, originals, set(slices), original_modes
                )
            except PatchApplicationError as e:
                restore_failures = self._restore(originals, repo_root, original_modes)
                if restore_failures:
                    return _rollback_report(
                        restore_failures,
                        "",
                        f"patch rejected ({e})",
                    )
                tampered, failures = _verification_tampered()
                if tampered:
                    return _tamper_report(failures)
                last_error = str(e)
                repair_note = f"patch did not match the code: {e}"
                continue
            tampered, failures = _verification_tampered()
            if tampered:
                return _tamper_report(failures)

            verification = self._run_verification(repo_root, list(originals))
            if verification.passed:
                return RunReport(
                    status=RunStatus.PATCHED_VERIFIED,
                    decision=decision,
                    patches=patches,
                    verification=verification,
                    repair_note=repair_note,
                    arbitration=arbitration,
                )

            # Failed verification: the next attempt's top-of-loop reset (or
            # the final _finish_failure) restores originals exactly once.
            repair_note = triage_failure(verification, repo_root)
            last_error = repair_note

        return _finish_failure(
            f"all attempts failed, files restored. Last error: {last_error}",
            f"all attempts failed, last error: {last_error}",
        )

    # ------------------------------------------------------------------

    def _run_verification(self, repo_root: str, changed_files: list[str]):
        """Call the runner with changed files when its signature supports it;
        older test doubles that accept only cwd keep working unchanged."""
        run = self._runner.run
        try:
            params = inspect.signature(run).parameters
        except (TypeError, ValueError):
            return run(repo_root)
        has_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if "changed_files" in params or has_kwargs:
            return run(repo_root, changed_files=changed_files)
        if "patched_files" in params:
            return run(repo_root, patched_files=changed_files)
        return run(repo_root)

    def _generate_and_rank(
        self, prompt: str, instruction: str
    ) -> tuple[str, dict | None]:
        """JB-3: when s1_rank_candidates > 0, draw N candidates and let S1
        pick the champion; verification remains the judge either way."""
        n = self._settings.s1_rank_candidates
        gov = LoadGovernor(
            limit=self._settings.s2_loadavg_limit,
            timeout_s=self._settings.s2_loadavg_timeout,
        )
        if n <= 1:
            gov.wait()
            return self._s2.generate_patch(prompt), None
        gov.wait()
        gen_multi = getattr(self._s2, "generate_patches", None)
        candidates: list[str]
        concurrency = max(
            1, int(getattr(self._settings, "s2_candidate_concurrency", 1))
        )
        if callable(gen_multi):
            candidates = gen_multi(prompt, n)
        elif concurrency > 1:
            # Older engines exposing only generate_patch can still use the
            # configured slots; order is preserved by future list order.
            workers = min(concurrency, n)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(self._generate_candidate, prompt, i) for i in range(n)
                ]
                candidates = [future.result() for future in futures]
        else:
            candidates = [self._s2.generate_patch(prompt)]
        if len(candidates) <= 1:
            return candidates[0], None
        rank = getattr(self._s1, "rank_patches", None)
        order: list[int] = (
            list(rank(instruction, candidates)) if callable(rank) else list(range(len(candidates)))
        )
        chosen = order[0]
        return candidates[chosen], {
            "candidates": len(candidates),
            "chosen": chosen,
            "order": order,
        }

    def _generate_candidate(self, prompt: str, index: int) -> str:
        temperature = candidate_temperature(self._settings.s2_temperature, index)
        fn = self._s2.generate_patch
        try:
            params = dict(inspect.signature(fn).parameters)
        except (TypeError, ValueError):
            params = {}
        accepts_temperature = "temperature" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if accepts_temperature:
            return fn(prompt, temperature=temperature)  # type: ignore[call-arg]
        return fn(prompt)

    def _collect_slices(
        self, decision: System1Decision, repo_root: str
    ) -> dict[str, str]:
        slices: dict[str, str] = {}
        root = Path(repo_root).resolve()
        for rel in decision.target_files:
            try:
                path = _safe_path(repo_root, rel)
                if _is_sensitive_path(rel, path, root):
                    raise PatchApplicationError(f"refusing sensitive target: {rel!r}")
                source = path.read_text(encoding="utf-8")
            except PatchApplicationError:
                raise  # traversal/sensitive must not silently become "no slices"
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            # One parse per file: shared suffix map, names+slices together.
            lang = language_for_path(rel)
            if lang is None:
                continue
            entries = symbol_entries(source, lang)
            by_name: dict[str, str] = {}
            for name, text in entries:
                by_name.setdefault(name, text)
            symbols = decision.target_symbols
            if not symbols:
                # Deterministic symbol targeting: prompt mentions a symbol
                # named verbatim in the file -> slice it (works in mock too).
                symbols = mentioned_symbol_names(
                    decision.micro_instruction, [name for name, _ in entries]
                )
            if symbols:
                parts: list[str] = []
                seen: set[str] = set()
                for symbol in symbols:
                    if symbol in seen:
                        continue
                    seen.add(symbol)
                    slice_ = by_name.get(symbol)
                    if slice_ is not None:
                        parts.append(slice_)
                if parts:
                    # Combine every mentioned symbol in stable order; a
                    # prompt naming alpha and beta must not lose alpha.
                    slices[rel] = "\n\n".join(parts)
            elif len(source) < 12_000:
                # Small file: whole-file slice is the honest context.
                slices[rel] = source
            else:
                # Big file with no verbatim symbol: whole-file exceeds the
                # S2's context budget, symbol-less extraction starves the
                # repair. Extract the file's top-level symbols and let the
                # S1 arbitrate which earns the slice — the same noul
                # treatment file targeting already gets. (Dogfood
                # 2026-10-08: external fixtures point at click's
                # _termui_impl.py, way over 12K, prompts name no symbol
                # verbatim → zero slices → ESCALATE.)
                cands = list(entries)
                if cands:
                    # The S1 decider enforces a 1-2050 token prompt limit
                    # (measured 2026-10-08: 38 questions with code stubs
                    # = 10.8K tokens -> 400 Bad Request). Cap the field to
                    # 16 candidates and keep each preview tiny so the rank
                    # question batch fits the budget.
                    cands = cands[:16]
                    ranked = self._s1.rank_patches(
                        decision.micro_instruction,
                        [f"{name}:\n{text[:150]}" for name, text in cands],
                    )
                    slices[rel] = cands[ranked[0]][1]
        return slices

    def _apply_and_write(
        self,
        patches: list[PatchBlock],
        repo_root: str,
        originals: dict[str, str | None],
        candidate_files: set[str] | None = None,
        original_modes: dict[str, int] | None = None,
    ) -> None:
        """Apply all file transforms in memory, then commit every file via
        temp+os.replace. Target writes are restricted to collected slices
        (new files may be created only outside sensitive/verification paths);
        failures restore originals immediately."""
        original_modes = original_modes if original_modes is not None else {}
        known_files = {p.file_path for p in patches if p.file_path}
        universe = known_files | (candidate_files or set())

        root = Path(repo_root).resolve()
        allowed_canonical: set[str] = set()
        for rel in candidate_files or set():
            try:
                allowed_canonical.add(
                    _safe_path(repo_root, rel).relative_to(root).as_posix()
                )
            except (PatchApplicationError, ValueError):
                continue

        by_canonical: dict[str, list[PatchBlock]] = {}
        paths_by_canonical: dict[str, Path] = {}
        for patch in patches:
            target: str | None = patch.file_path
            if not target:
                target = self._disambiguate_target(patch, universe, repo_root)
                if target is None:
                    if len(known_files) == 1:
                        target = next(iter(known_files))
                    elif len(universe) == 1:
                        target = next(iter(universe))
                    else:
                        raise PatchApplicationError(
                            "patch has no file path and target is ambiguous"
                        )
            path = _safe_path(repo_root, target)
            if _is_sensitive_path(target, path, root):
                raise PatchApplicationError(f"refusing sensitive target: {target!r}")
            canonical = path.relative_to(root).as_posix()
            if _is_verification_input(canonical):
                raise PatchApplicationError(
                    f"refusing to modify verification input: {canonical!r}"
                )
            if path.exists() and canonical not in allowed_canonical:
                raise PatchApplicationError(
                    f"patch target not in collected slices: {target!r}"
                )
            if (
                not path.exists()
                and canonical not in allowed_canonical
                and _is_verifier_shadow(canonical, self._settings.verify_command)
            ):
                raise PatchApplicationError(
                    f"refusing to create a verifier-shadowing file: {canonical!r}"
                )
            by_canonical.setdefault(canonical, []).append(patch)
            paths_by_canonical.setdefault(canonical, path)

        plans: dict[str, tuple[Path, str]] = {}
        pending_originals: dict[str, str | None] = {}
        pending_modes: dict[str, int] = {}
        for canonical, file_patches in by_canonical.items():
            path = paths_by_canonical[canonical]
            if canonical in originals:
                original = originals[canonical]
            elif canonical in pending_originals:
                original = pending_originals[canonical]
            else:
                try:
                    with path.open("r", encoding="utf-8", newline="") as handle:
                        original = handle.read()
                    pending_modes[canonical] = stat.S_IMODE(path.stat().st_mode)
                except FileNotFoundError:
                    original = None
                except (OSError, UnicodeDecodeError) as e:
                    raise PatchApplicationError(f"cannot read {canonical}: {e}") from e
                pending_originals[canonical] = original
            if original is None:
                # Create-file semantics: concatenated replace blocks.
                if any(p.search_block.strip() != "" for p in file_patches):
                    raise PatchApplicationError(
                        f"{canonical} does not exist; new files need empty search blocks"
                    )
                new_content = "\n".join(p.replace_block for p in file_patches)
            else:
                new_content = apply_all(original, file_patches)
            try:
                new_content.encode("utf-8")
            except UnicodeError as e:
                raise PatchApplicationError(
                    f"replacement for {canonical} is not valid UTF-8: {e}"
                ) from e
            plans[canonical] = (path, new_content)

        originals.update(pending_originals)
        original_modes.update(pending_modes)
        try:
            for _canonical, (path, new_content) in plans.items():
                _atomic_write(path, new_content)
        except Exception as e:
            self._restore(originals, repo_root, original_modes)
            if isinstance(e, PatchApplicationError):
                raise
            if isinstance(e, OSError):
                raise PatchApplicationError(f"write failed: {e}") from e
            raise

    @staticmethod
    def _disambiguate_target(
        patch: PatchBlock, candidates: set[str], repo_root: str
    ) -> str | None:
        """Attribute a path-less patch by matching its search block against
        candidate file contents; exactly one match wins, else None."""
        from janus.patcher.engine import apply_patch

        contents: dict[str, str] = {}
        matches = []
        for rel in sorted(candidates):
            try:
                if rel not in contents:
                    contents[rel] = _safe_path(repo_root, rel).read_text(encoding="utf-8")
                apply_patch(contents[rel], patch)
            except (PatchApplicationError, OSError, UnicodeDecodeError):
                continue
            matches.append(rel)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _restore(
        originals: dict[str, str | None],
        repo_root: str,
        original_modes: dict[str, int] | None = None,
    ) -> list[str]:
        """Restore every original entry, returning paths that could not restore."""
        failures: list[str] = []
        original_modes = original_modes or {}
        for rel, content in originals.items():
            try:
                path = _entry_path(repo_root, rel)
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    if path.is_symlink():
                        path.unlink()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("w", encoding="utf-8", newline="") as handle:
                        handle.write(content)
                    mode = original_modes.get(rel)
                    if mode is not None:
                        path.chmod(mode)
            except (OSError, PatchApplicationError):
                failures.append(rel)
        return failures
