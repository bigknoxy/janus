"""Runtime configuration, sourced from env vars (prefix JANUS_) or a .env file.

Endpoints are never hardcoded; the local-laptop hosts live in env config.
"""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class JanusSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JANUS_", env_file=".env", extra="ignore")

    # --- System 1 (Laya) ---
    s1_backend: str = Field(
        default="laya", description="Decision engine backend: 'laya' | 'mock'"
    )
    s1_checkpoint: str = "convaiinnovations/laya"
    s1_subfolder: str = Field(
        default="typed-decisions",
        description="Laya checkpoint subfolder ('' = English root)",
    )
    s1_serve_url: str = Field(
        default="",
        description="If set, use a laya-serve HTTP backend instead of in-process",
    )
    confidence_threshold: float = Field(
        default=0.85, ge=0.0, le=1.0, description="Below this, escalate to the user"
    )
    s1_margin_floor: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description="Top1-top2 gap below which read-only/direct intents escalate",
    )
    s1_modify_margin_floor: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description="Modify intents share the base floor; vague-target rule carries safety",
    )
    s2_loadavg_limit: float = Field(
        default=0.0,
        ge=0.0,
        description="If >0, wait for /proc/loadavg < limit before each S2 call (0=off)",
    )
    s2_loadavg_timeout: float = Field(
        default=600.0, gt=0.0, description="Max seconds the governor queues before failing loudly"
    )
    s1_rank_candidates: int = Field(
        default=0,
        ge=0,
        le=3,
        description="JB-3: if >1, draw N patch candidates per attempt, S1 ranks champion",
    )
    s1_prompt_budget_tokens: int = Field(
        default=2050,
        gt=0,
        description="Hard prompt-token budget for the S1 decider (fail fast, typed error)",
    )
    s1_http_max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Bounded retries for transient S1 HTTP failures",
    )
    s1_http_backoff_s: float = Field(
        default=0.5,
        ge=0.0,
        description="Initial exponential backoff (seconds) between S1 HTTP retries",
    )

    # --- System 2 (local LLM, OpenAI-compatible) ---
    s2_base_url: str = Field(
        default="http://localhost:8080/v1",
        description="OpenAI-compatible endpoint for the generative model",
    )
    s2_model: str = "qwen3-4b"
    s2_temperature: float = Field(default=0.0, ge=0.0)
    s2_max_tokens: int = Field(default=2048, gt=0)
    s2_timeout_s: float = Field(
        default=480.0,
        gt=0.0,
        description="Measured laptop prefill ~155s/12KB prompt on 2 cores; ×3 headroom",
    )
    s2_log_raw: str = Field(
        default="", description="Path to append raw S2 outputs (falsifier corpus)"
    )
    s2_candidate_concurrency: int = Field(
        default=1,
        ge=1,
        le=8,
        description="Max parallel S2 candidate generations (1=serial default)",
    )
    s2_http_max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Bounded retries for transient S2 transport failures",
    )
    s2_http_backoff_s: float = Field(
        default=0.5,
        ge=0.0,
        description="Initial exponential backoff (seconds) between S2 transport retries",
    )

    @field_validator("s2_candidate_concurrency", mode="before")
    @classmethod
    def _parallel_bool(cls, value: object) -> object:
        # Accept common boolean spellings from env/string config: True = all slots.
        if isinstance(value, bool):
            return 8 if value else 1
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "yes", "on"}:
                return 8
            if lowered in {"false", "no", "off"}:
                return 1
        return value

    # --- Verification ---
    verify_command: str = Field(
        default="pytest -q", description="Shell command used to verify patches"
    )
    verify_timeout_s: float = Field(default=120.0, gt=0.0)
    verify_targeted: bool = Field(
        default=True,
        description="Derive targeted test files from patches, fallback to full suite",
    )
    max_repair_attempts: int = Field(default=1, ge=0, le=3)
