"""Application configuration with dual-topology defaults and SecretStr protection."""

import re
from functools import lru_cache
from typing import Final, Literal, Self
from urllib.parse import quote_plus

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_OPENAI_REASONING_MODEL_RE: Final[re.Pattern[str]] = re.compile(r"^o[134](?:$|-)")
_OPENAI_MODEL_FAMILY_RE: Final[re.Pattern[str]] = re.compile(r"^(?:gpt-|chatgpt-|o[134](?:$|-))")
_GEMINI_THINKING_LEVEL_MODEL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:models/)?gemini-(?:[3-9]|\d{2,})(?:$|[.-])"
)
_GEMINI_FIXED_SAMPLING_MODELS: Final[frozenset[str]] = frozenset(
    {
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-4-carbon",
    }
)


def is_openai_reasoning_model(model_name: str) -> bool:
    """Return True for OpenAI o-series reasoning models that reject `temperature`."""
    return bool(_OPENAI_REASONING_MODEL_RE.match(model_name.strip().lower()))


def is_gemini_thinking_level_model(model_name: str) -> bool:
    """Return True for Gemini 3+ models configured with `thinking_level` instead of budget."""
    return bool(_GEMINI_THINKING_LEVEL_MODEL_RE.match(model_name.strip().lower()))


def uses_fixed_gemini_sampling(model_name: str) -> bool:
    """Return True for Gemini models using fixed sampling defaults that ignore `temperature`."""
    cleaned = model_name.strip().lower()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    cleaned = re.sub(r"-\d{3}$", "", cleaned)
    return cleaned in _GEMINI_FIXED_SAMPLING_MODELS


def detect_model_provider_family(
    model_name: str,
) -> Literal["gemini", "openai", "anthropic"] | None:
    """Infer explicit provider family from well-known model prefixes, or None if custom."""
    cleaned = model_name.strip().lower()
    if cleaned.startswith("gemini-"):
        return "gemini"
    if cleaned.startswith("claude-"):
        return "anthropic"
    if _OPENAI_MODEL_FAMILY_RE.match(cleaned):
        return "openai"
    return None


GEMINI_MODEL_PRICING_USD_PER_1M: Final[dict[str, tuple[float, float]]] = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-4-argon": (2.00, 10.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-carbon": (2.00, 10.00),
}
ALLOWED_GEMINI_CRITIC_MODELS: Final[frozenset[str]] = frozenset(GEMINI_MODEL_PRICING_USD_PER_1M)
ALLOWED_GEMINI_AUDITOR_MODELS: Final[frozenset[str]] = ALLOWED_GEMINI_CRITIC_MODELS


class Settings(BaseSettings):
    """Runtime settings defaulting to host-mapped ports and supporting Docker overrides."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Core application metadata
    app_name: str = "codesight-ai"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # FastAPI Gateway (host port 8082 avoids FlintFlow 8080 & DocuMind 8081)
    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8082, ge=1, le=65535)

    # PostgreSQL 16 (host port 5433 avoids DocuMind 5432; 127.0.0.1 matches loopback Docker binds)
    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5433, ge=1, le=65535)
    postgres_user: str = "codesight"
    postgres_password: SecretStr = SecretStr("codesight_dev_password")
    postgres_db: str = "codesight"

    # Redis 7 (host port 6381 avoids FlintFlow 6379 & DocuMind 6380)
    redis_host: str = "127.0.0.1"
    redis_port: int = Field(default=6381, ge=1, le=65535)
    redis_db: int = Field(default=0, ge=0, le=15)
    redis_password: SecretStr | None = None

    # Qdrant (HTTP 6333 / gRPC 6334)
    qdrant_host: str = "127.0.0.1"
    qdrant_http_port: int = Field(default=6333, ge=1, le=65535)
    qdrant_grpc_port: int = Field(default=6334, ge=1, le=65535)
    qdrant_collection_name: str = "codesight_ast_index"

    # Health probe timeout
    health_timeout_seconds: float = Field(default=1.5, gt=0.0, le=60.0)

    # Week 1 E2E milestone smoke review behavior (set False when LangGraph AI pipeline takes over)
    week1_smoke_inline_comment: bool = True

    # Hybrid Code RAG indexing & Gemini embedding quota discipline
    index_embed_code_chunks: bool = False
    gemini_embed_tpm_budget: int = Field(default=25_000, ge=1_000)
    gemini_embed_concurrency: int = Field(default=2, ge=1, le=10)
    index_task_soft_time_limit_seconds: int = Field(default=300, ge=30)
    index_task_hard_time_limit_seconds: int = Field(default=360, ge=60)
    pr_task_soft_time_limit_seconds: int = Field(default=120, ge=30)
    pr_task_hard_time_limit_seconds: int = Field(default=150, ge=60)

    # Multi-agent LangGraph LLM orchestration (kept separate from embedding limits)
    llm_provider: Literal["gemini", "openai", "anthropic"] = "gemini"
    auditor_model: str = "gemini-3.5-flash-lite"
    critic_model: str = "gemini-4-hydrogen"
    gemini_thinking_level: Literal["minimal", "low", "medium", "high", "xhigh"] | None = "low"
    critic_min_confidence: float = Field(default=0.90, ge=0.75, le=1.0, allow_inf_nan=False)
    llm_max_concurrency: int = Field(default=3, ge=1, le=10)
    langfuse_tracing_enabled: bool = True
    max_reviewable_files: int = Field(default=40, ge=1, le=500)
    max_diff_batches: int = Field(default=5, ge=1, le=20)
    pr_review_sla_budget_seconds: float = Field(default=22.0, gt=0.0, le=120.0)

    # Optional Phase 2+ secrets (kept None until configured)
    github_app_id: str | None = None
    github_private_key: SecretStr | None = None
    github_webhook_secret: SecretStr | None = None
    github_token: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_project_id: str | None = None
    benchmark_report_path: str = "evals/results/latest_benchmark.json"

    # Optional Milestone 2 live evaluation overrides
    codesight_live_py_repo: str | None = None
    codesight_live_ts_repo: str | None = None
    codesight_qdrant_container: str | None = None

    @model_validator(mode="after")
    def _validate_production_secrets(self) -> Self:
        if (
            self.app_env == "production"
            and self.postgres_password.get_secret_value() == "codesight_dev_password"
        ):
            raise ValueError("POSTGRES_PASSWORD must not use the dev default in production.")
        if self.index_task_hard_time_limit_seconds <= self.index_task_soft_time_limit_seconds:
            raise ValueError(
                "INDEX_TASK_HARD_TIME_LIMIT_SECONDS must exceed INDEX_TASK_SOFT_TIME_LIMIT_SECONDS."
            )
        if self.pr_task_hard_time_limit_seconds <= self.pr_task_soft_time_limit_seconds:
            raise ValueError(
                "PR_TASK_HARD_TIME_LIMIT_SECONDS must exceed PR_TASK_SOFT_TIME_LIMIT_SECONDS."
            )
        cleaned_auditor = self.auditor_model.strip()
        cleaned_critic = self.critic_model.strip()
        if not cleaned_auditor:
            raise ValueError("AUDITOR_MODEL must not be empty.")
        if not cleaned_critic:
            raise ValueError("CRITIC_MODEL must not be empty.")
        self.auditor_model = cleaned_auditor
        self.critic_model = cleaned_critic
        if self.llm_provider == "gemini":
            if cleaned_auditor not in ALLOWED_GEMINI_AUDITOR_MODELS:
                raise ValueError(
                    "AUDITOR_MODEL must be a supported Gemini model "
                    "(e.g. 'gemini-2.5-flash', 'gemini-2.5-pro', 'gemini-3.5-flash-lite') "
                    "when LLM_PROVIDER is 'gemini'."
                )
            if cleaned_critic not in ALLOWED_GEMINI_CRITIC_MODELS:
                raise ValueError(
                    "CRITIC_MODEL must be a supported Gemini model "
                    "(e.g. 'gemini-2.5-flash', 'gemini-2.5-pro', 'gemini-3.5-flash-lite') "
                    "when LLM_PROVIDER is 'gemini'."
                )
        else:
            for env_name, model_val in (
                ("AUDITOR_MODEL", cleaned_auditor),
                ("CRITIC_MODEL", cleaned_critic),
            ):
                family = detect_model_provider_family(model_val)
                if family is not None and family != self.llm_provider:
                    raise ValueError(
                        f"{env_name}='{model_val}' belongs to provider '{family}', "
                        f"which conflicts with LLM_PROVIDER='{self.llm_provider}'. "
                        f"Set {env_name} to a valid '{self.llm_provider}' model."
                    )
        return self

    @property
    def has_github_app_credentials(self) -> bool:
        """Return True when both GITHUB_APP_ID and GITHUB_PRIVATE_KEY are non-empty."""
        return bool(
            self.github_app_id is not None
            and self.github_app_id.strip()
            and self.github_private_key is not None
            and self.github_private_key.get_secret_value().strip()
        )

    @property
    def has_github_token(self) -> bool:
        """Return True when a non-empty GITHUB_TOKEN PAT is configured."""
        return bool(self.github_token is not None and self.github_token.get_secret_value().strip())

    @property
    def has_github_credentials(self) -> bool:
        """Return True when either GitHub App or PAT credentials are configured."""
        return self.has_github_app_credentials or self.has_github_token

    @property
    def has_gemini_api_key(self) -> bool:
        """Return True when a non-empty GEMINI_API_KEY is configured."""
        return bool(
            self.gemini_api_key is not None and self.gemini_api_key.get_secret_value().strip()
        )

    @property
    def has_active_llm_api_key(self) -> bool:
        """Return True when the API key required by the active `llm_provider` is configured."""
        if self.llm_provider == "gemini":
            return self.has_gemini_api_key
        if self.llm_provider == "openai":
            return bool(
                self.openai_api_key is not None and self.openai_api_key.get_secret_value().strip()
            )
        return bool(
            self.anthropic_api_key is not None and self.anthropic_api_key.get_secret_value().strip()
        )

    @property
    def has_langfuse_credentials(self) -> bool:
        """Return True when both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are non-empty."""
        return bool(
            self.langfuse_public_key is not None
            and self.langfuse_public_key.strip()
            and self.langfuse_secret_key is not None
            and self.langfuse_secret_key.get_secret_value().strip()
        )

    def _build_postgres_dsn(self, scheme: str) -> str:
        user = quote_plus(self.postgres_user)
        password = quote_plus(self.postgres_password.get_secret_value())
        return (
            f"{scheme}://{user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def postgres_dsn(self) -> str:
        """PostgreSQL DSN for asyncpg connections."""
        return self._build_postgres_dsn("postgresql")

    @property
    def sqlalchemy_async_dsn(self) -> str:
        """PostgreSQL DSN for SQLAlchemy 2.0 async engine."""
        return self._build_postgres_dsn("postgresql+asyncpg")

    @property
    def redis_url(self) -> str:
        """Redis broker and cache URL."""
        raw_pw = self.redis_password.get_secret_value() if self.redis_password else ""
        auth = f":{quote_plus(raw_pw)}@" if raw_pw else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def qdrant_http_url(self) -> str:
        """Qdrant HTTP base URL."""
        return f"http://{self.qdrant_host}:{self.qdrant_http_port}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()


def effective_gemini_thinking_level(settings: Settings) -> str | None:
    """Return normalized Gemini 3+ `thinking_level` when active for auditor or critic."""
    if settings.llm_provider != "gemini" or settings.gemini_thinking_level is None:
        return None
    if not (
        is_gemini_thinking_level_model(settings.auditor_model)
        or is_gemini_thinking_level_model(settings.critic_model)
    ):
        return None
    cleaned = settings.gemini_thinking_level.strip().lower()
    return cleaned or None
