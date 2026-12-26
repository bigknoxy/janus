"""Laya-backed System 1.

Laya is a non-autoregressive decision model: typed questions in, calibrated
answers out, one forward pass. It imports lazily — the 808MB checkpoint and
the `laya` package are only touched when this engine is actually constructed
(`pip install janus-code[laya]`).
"""

import json
import math
import re
import time
from pathlib import Path
from typing import Any

from janus.context.ast_pruner import definition_names
from janus.core.config import JanusSettings
from janus.core.types import IntentType, System1Decision
from janus.system1.base import enforce_confidence_gate
from janus.system1.schemas import (
    DEFAULT_MARGIN_FLOOR,
    file_relevance_question,
    intent_questions,
)

_CALIBRATION_CANDIDATES = (
    Path("dev/calibration.json"),                            # run from the repo root
    Path(__file__).parents[3] / "dev" / "calibration.json",  # repo checkout, any CWD
)


class System1BackendError(RuntimeError):
    """System 1 backend failed after bounded retries or returned a bad reply."""


class System1PromptBudgetError(System1BackendError):
    """The S1 prompt exceeds the decider's hard token/context budget."""


# Backwards/forwards-friendly aliases for callers that prefer S1 naming.
S1BackendError = System1BackendError
S1PromptBudgetError = System1PromptBudgetError
System1HTTPError = System1BackendError
PromptBudgetError = System1PromptBudgetError

# path -> (mtime_ns, size, fitted_temperature_or_None)
_CALIBRATION_CACHE: dict[str, tuple[int, int, float | None]] = {}


def _calibration_temperature(path: Path) -> float | None:
    """Read fitted T with a path+mtime/size cache (edits invalidate)."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path.resolve())
    cached = _CALIBRATION_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    t: float | None
    try:
        t = float(json.loads(path.read_text())["fitted_temperature"])
    except (OSError, ValueError, KeyError, TypeError):
        t = None
    _CALIBRATION_CACHE[key] = (st.st_mtime_ns, st.st_size, t)
    return t


def _apply_calibration(
    scores: dict[str, float],
    candidates: tuple[Path, ...] = _CALIBRATION_CANDIDATES,
) -> dict[str, float]:
    """Apply the fitted domain temperature (dev/calibration.json) if present.

    sig(logit(p)/T) is monotonic for T>0, so the argmax — the routing — is
    INVARIANT: the scaling only sharpens the confidence and margin the gate
    reads. Foreign prompts hedge their nouls near 0.5; a T<1 fitted on a
    labeled probe corpus lifts them over the escalation threshold without
    touching prompts the gate already routes. Missing file, bad JSON, or
    T==1 → scores unchanged. Per-box artifact: present only where fitted.
    """
    for path in candidates:
        t = _calibration_temperature(path)
        if t is not None:
            break
    else:
        return scores
    if not scores or t <= 0 or t == 1.0:
        return scores

    def _logit(p: float) -> float:
        p = min(max(p, 1e-6), 1 - 1e-6)
        return math.log(p / (1 - p))

    def _sig(x: float) -> float:
        return 1.0 / (1.0 + math.exp(-x))

    return {k: round(_sig(_logit(v) / t), 6) for k, v in scores.items()}


class LayaDecisionEngine:
    """DecisionEngineProtocol implementation over a local Laya Router."""

    def __init__(self, settings: JanusSettings | None = None) -> None:
        self._settings = settings or JanusSettings()
        # In-process mode: single checkpoint direct-load, NOT
        # Router(preload=True) — preload keeps 2 checkpoints resident
        # (~1.5GB) and OOMs the 14GiB laptop alongside the llama servers.
        self._agent: Any | None = None
        if not self._settings.s1_serve_url:
            try:
                import laya
            except ImportError as e:  # surfaced at construction, not mid-run
                raise RuntimeError(
                    "laya is not installed; run `pip install janus-code[laya]`"
                ) from e
            self._agent = laya.load(
                self._settings.s1_checkpoint,
                subfolder=(self._settings.s1_subfolder or None),
            )

    def _predict_http(self, state: dict, questions: dict) -> dict[str, Any]:
        """laya-serve backend (Jev-compatible /v1/systemone). Same schema,
        same decision assembler — the protocol seam is real.

        Transient failures retry with bounded exponential backoff. Oversized
        or server-rejected prompts (400/413) raise a clear typed error.
        """
        import httpx

        url = f"{self._settings.s1_serve_url.rstrip('/')}/v1/systemone"
        body: dict[str, Any] = {"state": state, "questions": questions}
        if self._settings.s1_subfolder:
            body["model"] = self._settings.s1_subfolder

        budget = int(getattr(self._settings, "s1_prompt_budget_tokens", 2050))
        estimated = _estimate_prompt_tokens(body)
        if estimated > budget:
            raise System1PromptBudgetError(
                f"S1 prompt budget exceeded: estimated {estimated} tokens > {budget}"
            )

        max_retries = max(0, int(getattr(self._settings, "s1_http_max_retries", 2)))
        backoff = max(0.0, float(getattr(self._settings, "s1_http_backoff_s", 0.5)))
        attempts = max_retries + 1

        for attempt in range(attempts):
            try:
                resp = httpx.post(url, json=body, timeout=180.0)
            except httpx.HTTPStatusError as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (400, 413):
                    detail = _response_text(getattr(e, "response", None))
                    raise System1PromptBudgetError(
                        f"S1 prompt rejected / budget exceeded (HTTP {code}): "
                        f"{detail[:300]}"
                    ) from e
                if (
                    code is None
                    or code in (408, 425, 429)
                    or code >= 500
                ) and attempt + 1 < attempts:
                    _retry_sleep(backoff, attempt)
                    continue
                raise System1BackendError(
                    f"laya-serve backend HTTP error after {attempts} attempt(s): {e}"
                ) from e
            except httpx.HTTPError as e:
                if attempt + 1 < attempts:
                    _retry_sleep(backoff, attempt)
                    continue
                raise System1BackendError(
                    f"laya-serve backend error after {attempts} attempt(s): {e}"
                ) from e

            status = getattr(resp, "status_code", 200)
            if not isinstance(status, int):
                status = 200
            if status in (408, 425, 429) or status >= 500:
                detail = _response_text(resp)
                if attempt + 1 < attempts:
                    _retry_sleep(backoff, attempt)
                    continue
                raise System1BackendError(
                    f"laya-serve backend HTTP {status} after {attempts} attempt(s): "
                    f"{detail[:200]}"
                )
            if status in (400, 413):
                detail = _response_text(resp)
                raise System1PromptBudgetError(
                    f"S1 prompt rejected / budget exceeded (HTTP {status}): "
                    f"{detail[:300]}"
                )
            if status >= 400:
                detail = _response_text(resp)
                raise System1BackendError(
                    f"laya-serve backend HTTP {status}: {detail[:300]}"
                )
            raise_for_status = getattr(resp, "raise_for_status", None)
            if callable(raise_for_status):
                try:
                    raise_for_status()
                except httpx.HTTPStatusError as e:
                    code = getattr(getattr(e, "response", None), "status_code", status)
                    if code in (400, 413):
                        raise System1PromptBudgetError(
                            f"S1 prompt rejected / budget exceeded (HTTP {code}): "
                            f"{_response_text(getattr(e, 'response', resp))[:300]}"
                        ) from e
                    raise System1BackendError(
                        f"laya-serve backend HTTP {code}: {e}"
                    ) from e
            try:
                return resp.json()
            except ValueError as e:
                raise System1BackendError(
                    f"laya-serve backend returned non-JSON: {e}"
                ) from e
        raise System1BackendError(
            f"laya-serve backend failed after {attempts} attempt(s)"
        )

    def rank_patches(self, instruction: str, candidates: list[str]) -> list[int]:
        """JB-3: noul arbitration over patch candidates; identity when the
        model has no signal (all < 0.5) — first-candidate-wins doctrine."""
        from janus.system1.patch_ranker import rank_by_scores, rank_questions

        questions = rank_questions(candidates)
        state = {"request": instruction, "repository": ""}
        self._check_prompt_budget(state, questions)
        if self._agent is not None:
            result: dict[str, Any] = self._agent.predict(state, questions)
        else:
            result = self._predict_http(state, questions)
        answers = result.get("answers", {})
        scores = [
            float(answers.get(f"patch:{i}", {}).get("noul", 0.0))
            for i in range(len(candidates))
        ]
        return rank_by_scores(scores)

    def _check_prompt_budget(self, state: dict, questions: dict) -> None:
        budget = int(getattr(self._settings, "s1_prompt_budget_tokens", 2050))
        body = {"state": state, "questions": questions}
        estimated = _estimate_prompt_tokens(body)
        if estimated > budget:
            raise System1PromptBudgetError(
                f"S1 prompt budget exceeded: estimated {estimated} tokens > {budget}"
            )

    def evaluate(self, user_prompt: str, repo_summary: str) -> System1Decision:
        state = {"request": user_prompt, "repository": repo_summary}

        questions: dict[str, dict] = intent_questions()
        # Candidate files = one noul question per repo_map line that looks
        # like a path, so file selection stays batchable and unbounded.
        # The skeleton signature goes inside each question: path-only
        # relevance starved the noul head on generic names (probe 2026-09-24).
        candidates = _candidate_files(repo_summary)
        # Deterministic-first targeting: a path named verbatim in the
        # prompt is the dominant signal and needs no model call. (Live
        # probe 2026-09-24: relevance nouls saturate near 0.5 for all
        # files — noise, not signal.)
        prompt_norm = " ".join(user_prompt.split())
        pinned = [p for p in candidates if _path_pinned(p, prompt_norm)]
        if not pinned:
            for path in candidates:
                questions[f"file:{path}"] = file_relevance_question(
                    path, candidates[path]
                )
        # The deterministic second anchor besides paths: symbols declared in
        # the repo map and named verbatim in the prompt. No model call.
        symbol_pins = _mentioned_repo_symbols(user_prompt, repo_summary)
        # Keep optional file-relevance questions inside the prompt budget;
        # intent questions are never dropped.
        budget = int(getattr(self._settings, "s1_prompt_budget_tokens", 2050))
        while (
            _estimate_prompt_tokens({"state": state, "questions": questions})
            > budget
        ):
            file_keys = [key for key in questions if key.startswith("file:")]
            if not file_keys:
                break
            questions.pop(file_keys[-1])

        self._check_prompt_budget(state, questions)
        if self._agent is not None:
            result: dict[str, Any] = self._agent.predict(state, questions)
        else:
            result = self._predict_http(state, questions)
        answers = result.get("answers", {})

        scores = {
            key[len("intent:"):]: float(ans.get("noul", 0.0))
            for key, ans in answers.items()
            if key.startswith("intent:")
        }
        raw_scores = dict(scores)  # the S1's own output, before any transform
        scores = _apply_calibration(scores)
        try:
            ranked_intents = sorted(scores, key=scores.get, reverse=True)  # type: ignore[arg-type]
            intent = IntentType(ranked_intents[0])
        except (IndexError, ValueError):
            intent, scores, ranked_intents = IntentType.UNCLEAR_ESCALATE, {}, []
        # Dogfood 2026-12-26 (task_drift_bait): an imperative write verb over an
        # anchored target IS a code change, even when the intent nouls tie. The
        # bait ("fix square in mathy.py which returns the square root instead
        # of the square") scored direct_action 0.5059 vs code_modification
        # 0.4928 (margin 0.013) — and because mathy.py pins the file, the gate's
        # anchor shortcut returns before the margin floor runs, so the tie
        # became a silent no-op instead of the edit the prompt asked for.
        # Anchors + verb, never nouls alone — and only to rescue a READ-ONLY
        # misroute: an S1 that escalated (or answered nothing) is respected.
        if (
            intent in (IntentType.DIRECT_ACTION, IntentType.EXPLANATION)
            and (pinned or symbol_pins)
            and _is_write_verb(user_prompt)
        ):
            intent = IntentType.CODE_MODIFICATION
        confidence = min(max(scores.get(intent, 0.0), 0.0), 1.0)
        # Dogfood 2026-10-07: the calibration's sharpening COMPRESSES
        # upper-plateau margins (both top scores saturate toward 1), so the
        # same S1 response flips from pass to escalate purely through the
        # transform — an artifact, not new information. The margin floor
        # (0.04) is calibrated for the raw scale, so it reads the RAW margin:
        # the S1's own uncertainty signal. Confidence stays calibrated —
        # lifting it over the threshold is the calibration's purpose.
        # (sig(logit(p)/T) is monotonic, so the ranking is identical.)
        margin = (
            raw_scores[ranked_intents[0]] - raw_scores[ranked_intents[1]]
            if len(ranked_intents) >= 2
            else 1.0
        )

        if pinned:
            target_files = pinned[:3]
        else:
            target_files = [
                key[len("file:"):]
                for key, ans in answers.items()
                if key.startswith("file:") and ans.get("noul", 0.0) >= 0.6
            ][:3]

        # Dogfood 2026-09-25: vague prompts hedge all nouls near 0.5 with
        # margins that overlap clear prompts — no probability gate separates
        # them, and file-relevance nouls also spike on vague asks. Rule:
        # a write request with NO literal anchor (no path, no symbol name
        # from the repo map) escalates deterministically.
        # Rerun evidence day-2: 'it's broken, make it work' assigned noul
        # 0.72 to mod.py and patched it — anchors only, never nouls alone.
        if intent == IntentType.CODE_MODIFICATION and not (pinned or symbol_pins):
            intent = IntentType.UNCLEAR_ESCALATE
        if symbol_pins and intent == IntentType.CODE_MODIFICATION:
            extra_files = _files_for_symbols(symbol_pins, repo_summary)
            target_files = list(dict.fromkeys(pinned + extra_files + target_files))[:3]

        decision = System1Decision(
            intent=intent,
            confidence=confidence,
            margin=margin,
            target_files=target_files,
            anchored=bool(pinned or symbol_pins),
            target_symbols=symbol_pins,
            micro_instruction=" ".join(user_prompt.split()),
            requires_s2=intent == IntentType.CODE_MODIFICATION,
        )
        return enforce_confidence_gate(
            decision,
            self._settings.confidence_threshold,
            margin_floor=getattr(self._settings, "s1_margin_floor", DEFAULT_MARGIN_FLOOR),
            modify_margin_floor=getattr(self._settings, "s1_modify_margin_floor", 0.04),
        )


def _line_defined_symbols(line: str) -> list[str]:
    """Symbol names declared on a repo_map line (Python or JavaScript)."""
    return definition_names(line)


def _path_pinned(path: str, prompt_norm: str) -> bool:
    """Path/basename match at token/path boundaries (no substring pins)."""

    def _contains(token: str) -> bool:
        token = token.removeprefix("./")
        return (
            re.search(
                rf"(?<![\w/.-])(?:\./)?{re.escape(token)}(?![\w/-]|\.\w)",
                prompt_norm,
            )
            is not None
        )

    if _contains(path):
        return True
    return "/" in path and _contains(path.rsplit("/", 1)[-1])


# Imperative write verbs a prompt can open with ("fix x in y.py", "add
# type hints"). Conservative: the prompt's FIRST word only, so a question
# that mentions a fix ("does the buggy calculate_tax ... explain") never
# matches. Paired with a literal anchor in evaluate().
_WRITE_VERBS = frozenset(
    [
        "add", "annotate", "change", "correct", "delete", "edit", "fix",
        "implement", "migrate", "patch", "refactor", "remove", "rename",
        "repair", "replace", "rewrite", "simplify", "update", "write",
    ]
)


def _is_write_verb(prompt: str) -> bool:
    """True when the prompt opens with an imperative write verb."""
    head = prompt.split(None, 1)[:1]
    return bool(head) and head[0].strip("\"'`.,:;!?").casefold() in _WRITE_VERBS


def _mentioned_repo_symbols(prompt: str, repo_summary: str) -> list[str]:
    """Symbols defined in the repo map that are named verbatim in the
    prompt (word-boundary). The deterministic second anchor besides paths."""
    pinned: list[str] = []
    for line in repo_summary.splitlines():
        for name in _line_defined_symbols(line):
            if len(name) >= 3 and re.search(
                rf"(?<![\w]){re.escape(name)}(?![\w])", prompt
            ):
                pinned.append(name)
    return pinned


def _files_for_symbols(symbols: list[str], repo_summary: str) -> list[str]:
    """Files whose repo_map line declares one of the pinned symbols."""
    files: list[str] = []
    wanted = set(symbols)
    for line in repo_summary.splitlines():
        token = line.strip().split(" ", 1)[0]
        if "/" not in token and "." not in token:
            continue  # signature lines (def/class heads) are not files
        if any(name in wanted for name in _line_defined_symbols(line)):
            files.append(token)
    return files


def _candidate_files(repo_summary: str) -> dict[str, str]:
    """Map path-like tokens from a repo_map summary to their signature lines."""
    paths: dict[str, str] = {}
    for line in repo_summary.splitlines():
        stripped = line.strip()
        token = stripped.split(" ", 1)[0]
        if "/" in token or "." in token:
            paths[token] = stripped[len(token):].strip()[:120]
    return dict(list(paths.items())[:64])  # question budget guard




def _estimate_prompt_tokens(payload: dict[str, Any]) -> int:
    """Deterministic conservative char/4 token estimate for the S1 payload."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return max(1, (len(raw) + 3) // 4)


def _response_text(resp: Any) -> str:
    try:
        text = getattr(resp, "text", "")
        if isinstance(text, str):
            return text
    except Exception:  # pragma: no cover - defensive for fake transports
        pass
    try:
        return json.dumps(resp.json())
    except Exception:
        return ""


def _retry_sleep(backoff: float, attempt: int) -> None:
    delay = backoff * (2**attempt)
    if delay > 0:
        time.sleep(delay)
