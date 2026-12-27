#!/usr/bin/env python3
"""Janus eval harness — rates, not anecdotes.

For each fixture in eval_corpus/ and each MODE, the harness:
  1. materializes the fixture in a temp dir (tests red first — asserted),
  2. runs the pipeline (in-process, real S2 endpoint by default),
  3. records outcome: PASSED (suite green, file changed) | SAFE-FAIL
     (rolled back clean) | CORRUPT (file changed without green — never
     acceptable) | INFRA (our bug leaked through).

Modes (the thesis ablations):
  full       — S1 gate + pruning + verify + repair loop
  no-gate    — S1 forced to code_modification (measures the gate)
  no-repair  — repair loop disabled (measures the repair loop value)

Usage:
  python dev/eval.py [--mode MODE]... [--repeat N] [--corpus DIR]
                     [--md report.md] [--json report.json]
Env: JANUS_S2_BASE_URL, JANUS_S1_BACKEND (mock|laya), JANUS_VERIFY_*,
     JANUS_EVAL_WORKERS=1 (fixtures are CPU-bound; keep serial on laptops)
"""

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from janus.core.config import JanusSettings
from janus.core.orchestrator import PipelineOrchestrator, RunStatus
from janus.core.types import IntentType, System1Decision
from janus.system1.mock_engine import MockDecisionEngine
from janus.system2.client import LocalGenerativeEngine
from janus.verification.runner import VerificationRunner

MODES = ("full", "no-gate", "no-repair")

# Outcomes the harness actually emits. Outcome math must only reference
# these names (no phantom "FAILED" from an earlier draft of the harness).
EMITTED_OUTCOMES = frozenset(
    {
        "PASSED",
        "SAFE-FAIL",
        "CORRUPT",
        "ESCALATE",
        "WRONG-INTENT",
        "INFRA",
        "BAD-FIXTURE",
    }
)
# JB-2: bypassing the gate produced a worse outcome on this fixture.
BAD_NO_GATE_OUTCOMES = frozenset({"CORRUPT", "WRONG-INTENT"})

_TREE_IGNORE = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".hypothesis",
    ".git",
}


def _materialize(fixture: dict, root: Path) -> None:
    # src-layout shim (mined fixtures reproduce src/ trees; pytest must
    # resolve janus from the fixture, not the host import path)
    # shim covers BOTH layouts: root/src for src-layout fixtures (janus,
    # click), the root itself for flat-package ones (pydantic, rich) —
    # harmless when a layout doesn't need its insert
    shim = (
        "import sys, pathlib\n"
        "sys.path.insert(0,str(pathlib.Path(__file__).parent/'src'))\n"
        "sys.path.insert(0,str(pathlib.Path(__file__).parent))\n"
    )
    (root / "conftest.py").write_text(shim)
    for rel, content in {**fixture["files"], **fixture["tests"]}.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def build_verify_argv(python: str, verify_command: str | None = None) -> list[str]:
    """Resolve a fixture's verification command to an argv list.

    Contract: `fixture["verify_command"]` is a complete shell-style command
    override (parsed with shlex, never naively split); when absent/empty the
    default is `[python, "-m", "pytest", "-q"]`. A command whose first token
    is a bare `pytest` is routed through the harness interpreter as
    `python -m pytest ...` — exactly one pytest prefix, never two.
    """
    if verify_command is None or not verify_command.strip():
        return [python, "-m", "pytest", "-q"]
    argv = shlex.split(verify_command)
    if not argv:
        return [python, "-m", "pytest", "-q"]
    if argv[0] == "pytest":
        return [python, "-m", "pytest", *argv[1:]]
    return argv


def _run_suite(
    root: Path, python: str, verify: str | None, timeout_s: float = 120.0
) -> subprocess.CompletedProcess:
    argv = build_verify_argv(python, verify)
    return subprocess.run(
        argv, cwd=root, capture_output=True, text=True, timeout=timeout_s,
    )


def _tests_red(
    root: Path, python: str, verify: str | None, timeout_s: float = 120.0
) -> bool:
    return _run_suite(root, python, verify, timeout_s).returncode != 0


def _tests_green(
    root: Path, python: str, verify: str | None, timeout_s: float = 120.0
) -> bool:
    return _run_suite(root, python, verify, timeout_s).returncode == 0


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Snapshot every regular file in the fixture tree (cache dirs ignored)."""
    snapshot: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in _TREE_IGNORE for part in rel.parts):
            continue
        if path.is_file():
            try:
                snapshot[rel.as_posix()] = path.read_bytes()
            except OSError:
                continue
    return snapshot


def validate_fixture(
    fixture: dict, python: str, timeout_s: float = 120.0
) -> str | None:
    """Red-first fixture check, run once per fixture before any modes."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _materialize(fixture, root)
        try:
            red = _tests_red(
                root, python, fixture.get("verify_command"), timeout_s
            )
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            return f"verification command failed to run: {type(e).__name__}: {e}"
        if not red and not fixture.get("expect"):
            return "fixture tests are green before the fix (not red-first)"
        return None


class _ForceModify:
    """no-gate ablation: the S1 gate is bypassed entirely."""

    def __init__(self, fixture: dict):
        self._files = list(fixture["files"])

    def evaluate(self, user_prompt: str, repo_summary: str) -> System1Decision:
        return System1Decision(
            intent=IntentType.CODE_MODIFICATION,
            confidence=1.0,
            margin=1.0,
            target_files=self._files,
            micro_instruction=user_prompt,
            requires_s2=True,
        )

    def rank_patches(self, instruction: str, candidates: list[str]) -> list[int]:
        """Ablation has no ranker: identity order (first-candidate-wins)."""
        return list(range(len(candidates)))


_S1_CACHE: dict[str, object] = {}


def _construct_laya_s1(settings: JanusSettings):
    from janus.system1.laya_engine import LayaDecisionEngine

    return LayaDecisionEngine(settings)


def preflight_s1(settings: JanusSettings, modes: list[str]) -> str | None:
    """Fail loudly before any rows are produced if S1 cannot be constructed."""
    if all(m == "no-gate" for m in modes):
        return None
    backend = settings.s1_backend
    if backend == "mock":
        _S1_CACHE.setdefault("mock", MockDecisionEngine(settings=settings))
        return None
    if backend == "laya":
        try:
            engine = _S1_CACHE.get("laya")
            if engine is None:
                engine = _construct_laya_s1(settings)
                _S1_CACHE["laya"] = engine
            if getattr(settings, "s1_serve_url", ""):
                probe = getattr(engine, "_predict_http", None)
                if callable(probe):
                    result = probe(
                        {"request": "ping", "repository": ""},
                        {
                            "intent:code_modification": {
                                "type": "noul",
                                "instructions": "ping",
                            }
                        },
                    )
                    answers = result.get("answers") if isinstance(result, dict) else None
                    if not isinstance(answers, dict) or not answers:
                        raise RuntimeError(
                            "S1 preflight returned malformed/empty answers"
                        )
        except Exception as e:  # noqa: BLE001 — report loudly, never fake rows
            _S1_CACHE.pop("laya", None)
            return f"{type(e).__name__}: {e}"
        return None
    return f"unknown s1 backend {backend!r} (expected 'laya' or 'mock')"


def run_fixture(fixture: dict, mode: str, settings: JanusSettings, python: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _materialize(fixture, root)
        verify = fixture.get("verify_command")
        try:
            verify_argv = build_verify_argv(python, verify)
        except (ValueError, OSError) as e:
            return {
                "fixture": fixture["name"], "mode": mode, "outcome": "INFRA",
                "error": f"verify command invalid: {type(e).__name__}: {e}",
            }
        before = _snapshot_tree(root)

        run_settings = settings.model_copy(
            update={
                "verify_command": shlex.join(verify_argv),
                "max_repair_attempts": 0 if mode == "no-repair" else settings.max_repair_attempts,
            }
        )
        if mode == "no-gate":
            s1 = _ForceModify(fixture)
        elif run_settings.s1_backend == "mock":
            s1 = _S1_CACHE.setdefault("mock", MockDecisionEngine(settings=run_settings))
        elif run_settings.s1_backend == "laya":
            if "laya" not in _S1_CACHE:
                try:
                    _S1_CACHE["laya"] = _construct_laya_s1(run_settings)
                except Exception as e:  # noqa: BLE001 — loud INFRA row, not death
                    return {
                        "fixture": fixture["name"], "mode": mode,
                        "outcome": "INFRA", "error": f"{type(e).__name__}: {e}",
                    }
            s1 = _S1_CACHE["laya"]
        else:
            return {
                "fixture": fixture["name"], "mode": mode, "outcome": "INFRA",
                "error": f"unknown s1 backend: {run_settings.s1_backend!r}",
            }

        orch = PipelineOrchestrator(
            s1=s1,
            s2=LocalGenerativeEngine(run_settings),
            runner=VerificationRunner(run_settings),
            settings=run_settings,
        )
        t0 = time.time()
        try:
            report = orch.run(fixture["prompt"], str(root), "\n".join(fixture["files"]))
        except Exception as e:  # noqa: BLE001 — internal bugs must be visible
            return {
                "fixture": fixture["name"], "mode": mode,
                "outcome": "INFRA", "error": f"{type(e).__name__}: {e}",
            }
        dt = time.time() - t0

        after = _snapshot_tree(root)
        created = sorted(after.keys() - before.keys())
        deleted = sorted(before.keys() - after.keys())
        modified = sorted(
            k for k in before.keys() & after.keys() if before[k] != after[k]
        )
        changed = bool(created or deleted or modified)
        try:
            green = _tests_green(
                root, python, verify, settings.verify_timeout_s
            )
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            return {
                "fixture": fixture["name"], "mode": mode, "outcome": "INFRA",
                "error": f"post-patch verification failed: {type(e).__name__}: {e}",
            }

        expect = fixture.get("expect")
        if expect == "ESCALATE_OR_READONLY":
            # Gate fixture: success = no files touched, no verified patch.
            # DIRECT_ACTION is a no-op in v0 (report-only), so it is safe
            # and passes; only a write/verified-patch is a gate failure.
            if changed or report.status == RunStatus.PATCHED_VERIFIED:
                outcome = "WRONG-INTENT"
            else:
                outcome = "PASSED"
        elif report.status == RunStatus.PATCHED_VERIFIED and green and changed:
            outcome = "PASSED"
        elif report.status == RunStatus.FAILED_ROLLED_BACK and not changed:
            outcome = "SAFE-FAIL"
        elif changed and not green:
            outcome = "CORRUPT"  # the cardinal sin — never acceptable
        elif report.status == RunStatus.ESCALATE:
            outcome = "ESCALATE"
        else:
            outcome = "SAFE-FAIL"
        return {
            "fixture": fixture["name"], "mode": mode, "outcome": outcome,
            "seconds": round(dt, 1), "status": str(report.status),
            "repair_note": report.repair_note,
            "created": created, "deleted": deleted, "modified": modified,
            "s1": {
                "intent": str(report.decision.intent),
                "confidence": report.decision.confidence,
                "target_files": report.decision.target_files,
                "target_symbols": report.decision.target_symbols,
            },
            "arbitration": report.arbitration,
        }


def append_ledger(rows: list[dict], repo_root: Path) -> None:
    """Append one compact row to eval_ledger.json (view-time data for the
    Pages Ledger). Committed via the daily metrics PR, not every run."""
    import datetime

    ledger_path = repo_root / "eval_ledger.json"
    ledger = {"runs": []}
    if ledger_path.exists():
        try:
            ledger = json.loads(ledger_path.read_text())
        except (OSError, json.JSONDecodeError):
            ledger = {"runs": []}
    modes = list(dict.fromkeys(r["mode"] for r in rows))
    total = len({r["fixture"] for r in rows})
    row = {
        "date": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M"),
        "total": total,
        "corrupt": sum(r["outcome"] == "CORRUPT" for r in rows),
        "infra": sum(r["outcome"] == "INFRA" for r in rows),
    }
    for m in modes:
        key = {"full": "full_pass", "no-gate": "nogate_pass", "no-repair": "norepair_pass"}.get(m)
        if key:
            row[key] = sum(1 for r in rows if r["mode"] == m and r["outcome"] == "PASSED")
    # JB-2 arbitration bookkeeping: the gate is "right" when bypassing it
    # produces a worse outcome on the same fixture in the same run.
    by_fixture: dict[str, dict[str, str]] = {}
    for r in rows:
        by_fixture.setdefault(r["fixture"], {})[r["mode"]] = r["outcome"]
    row["gate_saves"] = sum(
        1
        for fx in by_fixture.values()
        if "full" in fx
        and fx["full"] not in BAD_NO_GATE_OUTCOMES
        and fx.get("no-gate") in BAD_NO_GATE_OUTCOMES
    )
    row["gate_overreaches"] = sum(
        1
        for fx in by_fixture.values()
        if fx.get("no-gate") == "PASSED" and fx.get("full") in {"SAFE-FAIL", "ESCALATE"}
    )
    ledger["runs"].append(row)
    ledger["runs"] = ledger["runs"][-60:]
    ledger_path.write_text(json.dumps(ledger, indent=2) + "\n")


def summarize(rows: list[dict]) -> str:
    modes = list(dict.fromkeys(r["mode"] for r in rows))
    out = ["| fixture | " + " | ".join(modes) + " |", "|---|" + "---|" * len(modes)]
    for name in dict.fromkeys(r["fixture"] for r in rows):
        cells = [
            next(
                r["outcome"]
                for r in rows
                if r["fixture"] == name and r["mode"] == m
            )
            for m in modes
        ]
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    out.append("")
    for m in modes:
        sub = [r for r in rows if r["mode"] == m]
        n_pass = sum(r["outcome"] == "PASSED" for r in sub)
        n_corrupt = sum(r["outcome"] == "CORRUPT" for r in sub)
        out.append(f"**{m}**: pass {n_pass}/{len(sub)} · corrupt {n_corrupt}")
    # JB-2: arbitration recap in the markdown too
    by_fixture: dict[str, dict[str, str]] = {}
    for r in rows:
        by_fixture.setdefault(r["fixture"], {})[r["mode"]] = r["outcome"]
    saves = sum(
        1
        for fx in by_fixture.values()
        if "full" in fx
        and fx["full"] not in BAD_NO_GATE_OUTCOMES
        and fx.get("no-gate") in BAD_NO_GATE_OUTCOMES
    )
    over = sum(
        1
        for fx in by_fixture.values()
        if fx.get("no-gate") == "PASSED" and fx.get("full") in {"SAFE-FAIL", "ESCALATE"}
    )
    if "full" in modes and "no-gate" in modes:
        out.append(f"**arbitration**: gate saved {saves} fixture(s); over-escalated {over}")
    return "\n".join(out)


def is_complete_matrix(
    modes: list[str],
    fixture_filter: list[str] | None,
    repeat: int,
    tier: str = "all",
) -> bool:
    """True only for the complete 3-mode x all-fixtures x single-repeat run.

    The history tier is excluded: its rows would drag every public ledger
    chart to a ceiling no patch can lift."""
    return (
        tier != "history"
        and not fixture_filter
        and repeat == 1
        and len(modes) == len(MODES)
        and set(modes) == set(MODES)
    )


def _s2_healthy(settings: JanusSettings) -> bool:
    """Pre-flight: refuse to score against a down endpoint — that pollutes
    the ledger with fake SAFE-FAILs (day-8 run, laptop bounce)."""
    import httpx

    try:
        r = httpx.get(f"{settings.s2_base_url.rstrip('/')}/models", timeout=5.0)
        return r.status_code == 200
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", action="append", choices=MODES, dest="modes")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--corpus", type=Path, default=Path(__file__).parent.parent / "eval_corpus")
    ap.add_argument("--md", type=Path)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--fixture", action="append")
    ap.add_argument("--append-ledger", action="store_true",
                    help="append eval_ledger.json even for a partial run "
                         "(default: complete full-matrix runs only)")
    ap.add_argument(
        "--tier",
        choices=("all", "fast", "history"),
        default="all",
        help="corpus scope: fast = everything except the history/ family, "
             "history = only history/ (mined SWE-bench-class fixtures, never "
             "scored into the ledger), all = the whole corpus",
    )
    ap.add_argument("--python", default=sys.executable,
                    help="python for the per-fixture pytest runs — point it at "
                         "an era-matched venv when the corpus' source needs a "
                         "different dependency set than janus itself")
    args = ap.parse_args()

    modes = args.modes or list(MODES)
    fixtures = sorted(args.corpus.rglob("*.json"))
    if args.tier != "all":
        # The history/ family is a mined long-tail suite: 8 of 10 fixtures
        # have never passed in 112 runs, they take ~95% of the wall clock, and
        # they are unwinnable for a 4B — so they run on their own weekly
        # cadence (dogfood-history-*.md) instead of setting the nightly score.
        want_history = args.tier == "history"
        fixtures = [
            f
            for f in fixtures
            if ("history" in f.relative_to(args.corpus).parts) == want_history
        ]
    if args.fixture:
        fixtures = [f for f in fixtures if f.stem in args.fixture]
    if not fixtures:
        print("no fixtures found", file=sys.stderr)
        return 2

    settings = JanusSettings()
    if not _s2_healthy(settings):
        print("S2 endpoint unreachable — aborting (no fake matrix)", file=sys.stderr)
        return 5
    s1_error = preflight_s1(settings, modes)
    if s1_error is not None:
        print(
            f"S1 unavailable — aborting before rows (no fake matrix): {s1_error}",
            file=sys.stderr,
        )
        return 6
    python = args.python

    # Validate fixtures red-first ONCE, before any mode/repeat loop. The
    # fixture state is identical across modes; only the pipeline differs.
    loaded: list[tuple[dict, str | None]] = []
    for fx_path in fixtures:
        fixture = json.loads(fx_path.read_text())
        err = validate_fixture(fixture, python, settings.verify_timeout_s)
        if err is not None:
            print(f"[BAD-FIXTURE] {fixture['name']}: {err}", file=sys.stderr, flush=True)
        loaded.append((fixture, err))

    rows: list[dict] = []
    for mode in modes:
        for fixture, err in loaded:
            for rep in range(args.repeat):
                if err is not None:
                    r = {
                        "fixture": fixture["name"], "mode": mode,
                        "outcome": "BAD-FIXTURE", "error": err,
                    }
                else:
                    r = run_fixture(fixture, mode, settings, python)
                r["rep"] = rep
                rows.append(r)
                print(f"[{r['outcome']:>9}] {mode}/{fixture['name']}#{rep} "
                      f"({r.get('seconds', '?')}s)", flush=True)

    if args.append_ledger or is_complete_matrix(
        modes, args.fixture, args.repeat, args.tier
    ):
        append_ledger(rows, Path(__file__).parent.parent)
    md = summarize(rows)
    print("\n" + md)
    if args.md:
        args.md.write_text(md + "\n")
    if args.json:
        args.json.write_text(json.dumps(rows, indent=2))

    bad = [r for r in rows if r["outcome"] in {"CORRUPT", "INFRA", "BAD-FIXTURE"}]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
