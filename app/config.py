"""Application configuration, loaded from environment / .env.

Defaults are chosen so the service runs out of the box in `mock` LLM mode
(no credentials required). For a real model set LLM_MODE=azure plus the
AZURE_* values, or LLM_MODE=openai plus the OPENAI_* values for any
OpenAI-compatible API (OpenAI, Ollama, Groq, Gemini, GitHub Models, OpenRouter).
"""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ---- LLM ---------------------------------------------------------------
    # "mock" runs a deterministic planner (no external calls); "azure" uses Azure
    # OpenAI; "openai" uses any OpenAI-compatible chat-completions API.
    llm_mode: str = Field("mock", alias="LLM_MODE")
    azure_openai_endpoint: str | None = Field(None, alias="AZURE_OPENAI_ENDPOINT")
    azure_openai_api_key: str | None = Field(None, alias="AZURE_OPENAI_API_KEY")
    azure_openai_deployment: str = Field("gpt-4o", alias="AZURE_OPENAI_DEPLOYMENT")
    azure_openai_api_version: str = Field("2024-10-21", alias="AZURE_OPENAI_API_VERSION")
    # LLM_MODE=openai. Leave OPENAI_BASE_URL unset for OpenAI itself. Local
    # servers such as Ollama need no key.
    openai_base_url: str | None = Field(None, alias="OPENAI_BASE_URL")
    openai_api_key: str | None = Field(None, alias="OPENAI_API_KEY")
    openai_model: str | None = Field(None, alias="OPENAI_MODEL")
    llm_temperature: float = Field(0.0, alias="LLM_TEMPERATURE")

    @property
    def llm_model_name(self) -> str:
        """What answers the agent's model calls, for reports and evaluation history."""
        if self.llm_mode == "azure":
            return f"azure:{self.azure_openai_deployment}"
        if self.llm_mode == "openai":
            return f"openai:{self.openai_model}@{self.openai_base_url or 'api.openai.com'}"
        return self.llm_mode

    # ---- Database ----------------------------------------------------------
    # Never commit real credentials here. The default points at the local
    # docker-compose Postgres; every other environment sets DATABASE_URL (and
    # optionally CHECKPOINTER_DB_URL) through the environment or a .env file.
    database_url: str = Field(
        "postgresql+asyncpg://postgres:postgres@localhost:5432/agentic", alias="DATABASE_URL"
    )
    # psycopg (used by the LangGraph checkpointer) takes a plain postgresql://
    # URL. If unset, it is derived from DATABASE_URL.
    checkpointer_db_url_override: str | None = Field(None, alias="CHECKPOINTER_DB_URL")

    @property
    def checkpointer_db_url(self) -> str:
        if self.checkpointer_db_url_override:
            return self.checkpointer_db_url_override
        url = self.database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        # asyncpg spells TLS as ?ssl=require, libpq as ?sslmode=require
        return url.replace("?ssl=", "?sslmode=").replace("&ssl=", "&sslmode=")

    # ---- Business rules ----------------------------------------------------
    # Estimated account value at/above which ticket creation needs human approval.
    high_value_threshold: float = Field(10_000.0, alias="HIGH_VALUE_THRESHOLD")

    # ---- External systems --------------------------------------------------
    # If set, enrichment calls hit this URL (?domain=...); otherwise a mock is used.
    enrichment_api_url: str | None = Field(None, alias="ENRICHMENT_API_URL")
    # If set, the CRM client calls HubSpot; otherwise a mock dataset is used.
    hubspot_token: str | None = Field(None, alias="HUBSPOT_TOKEN")

    # ---- Resilience --------------------------------------------------------
    max_retries: int = Field(4, alias="MAX_RETRIES")
    retry_base_delay: float = Field(0.5, alias="RETRY_BASE_DELAY")
    retry_max_delay: float = Field(8.0, alias="RETRY_MAX_DELAY")
    request_timeout: float = Field(10.0, alias="REQUEST_TIMEOUT")

    # ---- Timeouts and step limits (Phase 3) --------------------------------
    # Every LLM call gets a hard ceiling and a bounded number of attempts; the
    # provider SDK's own retries are switched off so this is the only policy.
    llm_timeout_seconds: float = Field(60.0, alias="LLM_TIMEOUT_SECONDS")
    llm_max_attempts: int = Field(3, alias="LLM_MAX_ATTEMPTS")
    # After a 429 the provider's Retry-After is honoured, up to this cap; without
    # one, this is the wait. Free tiers rate-limit by the minute.
    llm_rate_limit_max_wait_seconds: float = Field(60.0, alias="LLM_RATE_LIMIT_MAX_WAIT_SECONDS")
    # Backoff between attempts of a retryable tool or LLM call (doubles each time).
    tool_retry_base_delay: float = Field(0.2, alias="TOOL_RETRY_BASE_DELAY")
    # Total time the agent may spend *working* on a run. Time spent waiting for
    # a human approval does not count (that wait is bounded by the approval TTL).
    run_deadline_seconds: float = Field(300.0, alias="RUN_DEADLINE_SECONDS")
    # LangGraph recursion_limit: maximum graph steps per invocation, so a model
    # stuck in a tool-calling loop is stopped instead of running forever.
    max_graph_steps: int = Field(25, alias="MAX_GRAPH_STEPS")
    # A run that keeps crashing is failed after this many recovery attempts.
    max_recovery_attempts: int = Field(5, alias="MAX_RECOVERY_ATTEMPTS")

    # ---- Durable runs and recovery -----------------------------------------
    # A run holds a lease while an instance is executing it. On startup, any
    # run still marked "running" whose lease has expired is treated as orphaned
    # by a crashed process and is resumed from its last checkpoint.
    run_lease_seconds: int = Field(300, alias="RUN_LEASE_SECONDS")
    recover_on_startup: bool = Field(True, alias="RECOVER_ON_STARTUP")
    # Upgrade the schema to the latest Alembic revision at startup. Turn off
    # where migrations run as a separate deploy step; the service then refuses
    # to start against an out-of-date schema.
    db_auto_migrate: bool = Field(True, alias="DB_AUTO_MIGRATE")

    # ---- Permissions and approvals (Phase 4) -------------------------------
    # Comma-separated key=principal:role entries; see app/auth.py.
    auth_enabled: bool = Field(True, alias="AUTH_ENABLED")
    api_keys: str = Field("", alias="API_KEYS")
    # OIDC / JWT sign-in for people (API keys stay for service accounts).
    # Enabled when OIDC_ISSUER and OIDC_AUDIENCE are set. The signing keys come
    # from OIDC_JWKS_URL, or from the issuer's discovery document if unset.
    oidc_issuer: str | None = Field(None, alias="OIDC_ISSUER")
    oidc_audience: str | None = Field(None, alias="OIDC_AUDIENCE")
    oidc_jwks_url: str | None = Field(None, alias="OIDC_JWKS_URL")
    oidc_algorithms: str = Field("RS256,ES256", alias="OIDC_ALGORITHMS")
    oidc_roles_claim: str = Field("roles", alias="OIDC_ROLES_CLAIM")
    # Claims tried in order for the principal's name (who approved, who asked).
    oidc_principal_claims: str = Field("preferred_username,email,sub", alias="OIDC_PRINCIPAL_CLAIMS")
    # Optional IdP-role -> service-role map, e.g. "Agent.Approver=approver,Agent.Admin=admin".
    # Without it, the claim must contain the service role names themselves.
    oidc_role_map: str = Field("", alias="OIDC_ROLE_MAP")
    oidc_leeway_seconds: int = Field(30, alias="OIDC_LEEWAY_SECONDS")
    # Minimum gap between JWKS refetches triggered by an unknown key id, so a
    # flood of junk tokens cannot hammer the identity provider.
    oidc_jwks_cache_seconds: float = Field(300.0, alias="OIDC_JWKS_CACHE_SECONDS")
    oidc_jwks_refresh_cooldown_seconds: float = Field(30.0, alias="OIDC_JWKS_REFRESH_COOLDOWN_SECONDS")

    # A pending approval expires after this long and is auto-rejected.
    approval_ttl_seconds: float = Field(86_400.0, alias="APPROVAL_TTL_SECONDS")
    approval_sweep_interval_seconds: float = Field(30.0, alias="APPROVAL_SWEEP_INTERVAL_SECONDS")

    # ---- Observability (Phase 5) -------------------------------------------
    # Optional Langfuse tracing; off unless both keys are set.
    langfuse_public_key: str | None = Field(None, alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: str | None = Field(None, alias="LANGFUSE_SECRET_KEY")
    langfuse_host: str = Field("https://cloud.langfuse.com", alias="LANGFUSE_HOST")

    # ---- Metrics and alerting ---------------------------------------------
    # If set, GET /metrics needs `Authorization: Bearer <METRICS_TOKEN>`.
    metrics_token: str | None = Field(None, alias="METRICS_TOKEN")
    metrics_refresh_seconds: float = Field(15.0, alias="METRICS_REFRESH_SECONDS")
    approval_expiry_warning_seconds: float = Field(3600.0, alias="APPROVAL_EXPIRY_WARNING_SECONDS")
    # Continuous audit-chain verification of recently changed runs.
    audit_verify_interval_seconds: float = Field(300.0, alias="AUDIT_VERIFY_INTERVAL_SECONDS")
    audit_verify_window_seconds: float = Field(3600.0, alias="AUDIT_VERIFY_WINDOW_SECONDS")
    audit_verify_batch: int = Field(500, alias="AUDIT_VERIFY_BATCH")

    # ---- Fault injection (tests / chaos drills only) ------------------------
    # Comma-separated crash points armed at startup, e.g.
    # FAULT_INJECT=after_ticket_insert. Ignored unless ALLOW_FAULT_INJECTION=true.
    allow_fault_injection: bool = Field(False, alias="ALLOW_FAULT_INJECTION")
    fault_inject: str = Field("", alias="FAULT_INJECT")


settings = Settings()
