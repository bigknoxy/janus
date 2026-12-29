"""Janus CLI — the two faces at the gate.

  janus "fix calculate_tax in calc.py" --root .
  janus doctor --root .

Exit codes for `janus run`:
  0 — success or no-op (patched_verified, read_only, direct_action)
  1 — failed and rolled back (failed_rolled_back)
  2 — reserved for CLI usage/parameter errors (from Typer/Click)
  3 — escalated for clarification (escalate)
  4 — rollback incomplete (rollback_incomplete)
  5 — internal error (uncaught crash, traceback printed)
"""

import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from janus.context.repo_map import repo_map
from janus.core.config import JanusSettings
from janus.core.orchestrator import PipelineOrchestrator, RunReport, RunStatus
from janus.core.types import IntentType, System1Decision
from janus.system1.base import DecisionEngineProtocol
from janus.system1.mock_engine import MockDecisionEngine
from janus.system2.client import LocalGenerativeEngine

app = typer.Typer(add_completion=False, no_args_is_help=False)
console = Console()

EXIT_SUCCESS = 0
EXIT_ROLLED_BACK = 1
EXIT_ESCALATE = 3
EXIT_ROLLBACK_INCOMPLETE = 4
EXIT_INTERNAL_ERROR = 5


def _build_s1(settings: JanusSettings) -> DecisionEngineProtocol:
    if settings.s1_backend == "laya":
        from janus.system1.laya_engine import LayaDecisionEngine

        return LayaDecisionEngine(settings)
    if settings.s1_backend == "mock":
        return MockDecisionEngine(settings)
    raise typer.BadParameter(f"unknown s1 backend: {settings.s1_backend!r}")


def _render_decision(decision: System1Decision) -> None:
    table = Table.grid(padding=(0, 2))
    table.add_row("intent", f"[bold]{decision.intent}[/bold]")
    table.add_row("confidence", f"{decision.confidence:.2f}")
    if decision.target_files:
        table.add_row("files", ", ".join(decision.target_files))
    if decision.target_symbols:
        table.add_row("symbols", ", ".join(decision.target_symbols))
    console.print(Panel(table, title="🚪 System 1", border_style="blue"))


def _render_report(report: RunReport) -> int:
    _render_decision(report.decision)
    status_style = {
        RunStatus.PATCHED_VERIFIED: "green",
        RunStatus.FAILED_ROLLED_BACK: "red",
        RunStatus.ROLLBACK_INCOMPLETE: "red",
        RunStatus.ESCALATE: "yellow",
        RunStatus.READ_ONLY: "cyan",
        RunStatus.DIRECT_ACTION: "cyan",
    }[report.status]
    body = report.message or f"{len(report.patches)} patch block(s)"
    if report.verification is not None:
        body += f"\nverify: exit {report.verification.exit_code}"
    console.print(Panel(body, title=f"⚡ {report.status}", border_style=status_style))
    return _exit_code_for_status(report.status)


_EXIT_CODES: dict[RunStatus, int] = {
    RunStatus.PATCHED_VERIFIED: EXIT_SUCCESS,
    RunStatus.READ_ONLY: EXIT_SUCCESS,
    RunStatus.DIRECT_ACTION: EXIT_SUCCESS,
    RunStatus.FAILED_ROLLED_BACK: EXIT_ROLLED_BACK,
    RunStatus.ESCALATE: EXIT_ESCALATE,
    RunStatus.ROLLBACK_INCOMPLETE: EXIT_ROLLBACK_INCOMPLETE,
}


def _exit_code_for_status(status: RunStatus) -> int:
    return _EXIT_CODES[status]


@app.command()
def run(
    prompt: Annotated[str | None, typer.Argument(help="The request for Janus")] = None,
    root: Annotated[str, typer.Option(help="Repo root to operate on")] = ".",
    s1_backend: Annotated[
        str | None,
        typer.Option(help="laya | mock (default: JANUS_S1_BACKEND / laya)"),
    ] = None,
    model: Annotated[str | None, typer.Option(help="Override the S2 model")] = None,
    s2_url: Annotated[str | None, typer.Option(help="Override the S2 base URL")] = None,
    threshold: Annotated[
        float | None, typer.Option(help="Confidence threshold (default 0.85)")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip escalation prompts")] = False,
) -> None:
    """Route a request through the dual-core pipeline.

    Exit codes: 0 success/no-op, 1 failed and rolled back, 2 CLI usage
    error (Typer/Click), 3 escalated, 4 rollback incomplete, 5 internal error.
    """
    try:
        if prompt is None:
            prompt = typer.prompt("What should Janus do")

        overrides: dict[str, object] = {}
        if s1_backend is not None:
            overrides["s1_backend"] = s1_backend
        if model:
            overrides["s2_model"] = model
        if s2_url:
            overrides["s2_base_url"] = s2_url
        if threshold is not None:
            overrides["confidence_threshold"] = threshold
        settings = JanusSettings(**overrides)  # type: ignore[arg-type]

        root_path = str(Path(root).resolve())
        summary = repo_map(root_path)

        orchestrator = PipelineOrchestrator(
            s1=_build_s1(settings),
            s2=LocalGenerativeEngine(settings),
            settings=settings,
        )
        report = orchestrator.run(prompt, root_path, summary)

        if (
            report.status == RunStatus.ESCALATE
            and not yes
            and sys.stdin.isatty()
            and typer.confirm(f"{report.message}\nProceed anyway with a best-effort attempt?")
        ):
            # Best-effort: strip the modulation gate by forcing the intent and
            # re-running; S2 still gets nothing unless S1 meant modification.
            forced = report.decision.model_copy(
                update={"intent": IntentType.CODE_MODIFICATION, "requires_s2": True}
            )
            report = orchestrator.run_forced(forced, root_path)
        exit_code = _render_report(report)
    except typer.Abort:
        raise
    except Exception:
        # Internal bugs stay loud (traceback on stderr) but must not share the
        # clean-rollback exit code with a typed FAILED_ROLLED_BACK report.
        console.print_exception()
        raise typer.Exit(code=EXIT_INTERNAL_ERROR) from None

    raise typer.Exit(code=exit_code)


@app.command()
def doctor(
    root: Annotated[str, typer.Option()] = ".",
    s1_backend: Annotated[
        str | None,
        typer.Option(help="laya | mock (default: JANUS_S1_BACKEND / laya)"),
    ] = None,
    s2_url: Annotated[str | None, typer.Option()] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check the moving parts: Laya install, S2 endpoint, repo map."""
    overrides: dict[str, object] = {}
    if s1_backend is not None:
        overrides["s1_backend"] = s1_backend
    settings = JanusSettings(**overrides)  # type: ignore[arg-type]
    if s2_url:
        settings = settings.model_copy(update={"s2_base_url": s2_url})

    checks: list[tuple[str, bool, str]] = []

    # System 1
    if settings.s1_serve_url:
        try:
            import httpx
            url = settings.s1_serve_url.rstrip('/')
            resp = httpx.get(url, timeout=5.0)
            if resp.status_code == 200:
                checks.append(("system1 (HTTP)", True, f"reachable: {url}"))
            else:
                checks.append(
                    ("system1 (HTTP)", False, f"HTTP error {resp.status_code}")
                )
        except Exception as e:
            checks.append(("system1 (HTTP)", False, str(e)[:80]))
    elif settings.s1_backend == "laya":
        try:
            import laya  # noqa: F401
            checks.append(("system1 (laya)", True, f"installed ({laya.__name__})"))
        except ImportError:
            checks.append(
                ("system1 (laya)", False, "pip install janus-code[laya]")
            )
    else:
        checks.append(("system1 (mock)", True, "offline deterministic engine"))

    # System 2 endpoint
    import httpx

    url = f"{settings.s2_base_url.rstrip('/')}/models"
    try:
        resp = httpx.get(url, timeout=5.0)
        names = [m.get("id", "?") for m in resp.json().get("data", [])][:5]
        checks.append(
            (
                "system2 endpoint",
                True,
                f"{url} → {', '.join(names) or 'no models listed'}",
            )
        )
    except Exception as e:
        checks.append(("system2 endpoint", False, str(e)[:80]))

    # Repo map
    summary = repo_map(str(Path(root).resolve()))
    n = len(summary.splitlines())
    checks.append(("repo map", bool(n), f"{n} file line(s), {len(summary)} chars"))

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "system1": {"ok": checks[0][1], "detail": checks[0][2]},
                    "system2": {"ok": checks[1][1], "detail": checks[1][2]},
                    "repo_map": {"ok": checks[2][1], "detail": checks[2][2]},
                }
            )
        )
        return

    table = Table(title="🩺 janus doctor")
    table.add_column("check")
    table.add_column("status")
    table.add_column("detail")
    for name, ok, detail in checks:
        table.add_row(name, "✅" if ok else "❌", detail)

    console.print(table)


if __name__ == "__main__":
    app()
