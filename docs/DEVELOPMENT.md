# Development

```bash
git clone https://github.com/bigknoxy/janus && cd janus
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest            # unit + property falsifiers + corpus replay + stub e2e
                  # coverage gate covers every shipped janus module (>=90%)
ruff check src tests dev
mypy              # type-check baseline for src/
```

## The corpus contract

Everything the system learns from real failure becomes **data**:

- Malformed model output → `tests/corpus/*.jsonl` (replayed as standing
  falsifier tests — never transcribed by hand)
- Reproducible bug → `eval_corpus/*.json` (fails red before the fix,
  green after; the harness refuses fixtures that can't fail)

## Eval

```bash
python dev/eval.py --md report.md --json report.json
# modes: full | no-gate | no-repair  (the thesis ablations)
# tiers: --tier all (default) | fast | history
```

Exit 1 on any CORRUPT/INFRA/BAD-FIXTURE row.

**Tiers.** The `history/` fixture family is a mined SWE-bench-class suite
(unwinnable for a 4B: 8 of 10 never pass, and they take ~95% of the wall
clock). It sets no score: `--tier fast` runs everything else (~25 min on the
authors' laptop) and `--tier history` runs only that family. History rows
never reach `eval_ledger.json`, which feeds the public Pages ledger, and
history prompts are quarantined out of the fine-tune corpus.

**Schedule.** Two fast-tier runs a day (03:17 and 12:30 UTC) and one history
tier on Saturdays (01:17 UTC) — `dev/install_cron.sh` installs all three.
Reports land as `logs/dogfood-<stamp>.md` and `logs/dogfood-history-<stamp>.md`.
Set `DOGFOOD_FREE_UNIT=<systemd unit>` to have `dev/dogfood_nightly.sh` stop a
memory-hungry local inference service for the duration of a run and start it
again on exit (otherwise the run can abort at the mem-guard); the variable is
carried into the cron lines when `dev/install_cron.sh` runs with it set.

## S1 calibration

```bash
# in-process (a box with the Laya checkpoint):
python dev/calibrate_s1.py --out dev/calibration.json
# or via an HTTP S1 backend (no checkpoint needed):
python dev/calibrate_s1.py --serve-url http://localhost:11434 \
    --subfolder tev1:0.8b --corpus eval_corpus/external --out dev/calibration.json
```

The fit minimizes the gate's objective (escalation rate + unsafe-routing
penalty, subject to route accuracy). `dev/calibration.json` is a per-box
gitignored artifact the engine reads per decision — deploying it takes
effect immediately, and a STALE one silently contaminates clean eval
comparisons: remove it before trusting a run. Never write it to the repo
while an eval is reading it.

## Live System 1 tests

Skipped by default; on a machine with the Laya package installed:

```bash
JANUS_LAYA_LIVE=1 pytest tests/test_laya_live.py
```

## Conventional commits

Releases are automated (release-please): use `feat:`, `fix:`, `perf:`.
Everything lands via PR to `main`; CI must be green.
