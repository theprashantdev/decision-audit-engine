from dataclasses import dataclass, field
import math
import os
from typing import Optional

from dotenv import load_dotenv

VALID_ENVS = {"development", "test", "production"}
VALID_PROVIDERS = {"openrouter", "deterministic"}
MIN_PRODUCTION_API_KEY_LEN = 16


def _parse_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean setting value: {raw!r}")


def _parse_int(raw: Optional[str], default: int, name: str, minimum: int = 1) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _parse_float(
    raw: Optional[str],
    default: float,
    name: str,
    minimum: float,
    maximum: float,
) -> float:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite number, got {raw!r}") from exc
    if not math.isfinite(value) or not (minimum <= value <= maximum):
        raise ValueError(f"{name} must be a finite float in [{minimum}, {maximum}], got {value}")
    return 0.0 if value == 0.0 else value


def _parse_origins(raw: Optional[str]) -> list[str]:
    if raw is None or raw.strip() == "":
        return []
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    if "*" in origins:
        raise ValueError("Wildcard '*' is not allowed in CORS_ALLOWED_ORIGINS.")
    return origins


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    app_env: str = "development"
    database_url: str = "sqlite:///./audit.db"
    provider_mode: str = "openrouter"
    openrouter_api_key: str = ""
    openrouter_model: str = "openai/gpt-4o-mini"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    provider_timeout_seconds: float = 30.0
    escalation_threshold: float = 0.75
    store_raw_prompt: bool = False
    store_raw_context: bool = False
    cors_allowed_origins: list[str] = field(default_factory=list)
    max_request_bytes: int = 32768
    max_prompt_chars: int = 4000
    max_context_bytes: int = 16384
    max_provider_response_bytes: int = 65536
    auto_migrate: bool = False
    log_level: str = "INFO"

    def validate(self) -> None:
        if self.app_env not in VALID_ENVS:
            raise ValueError(f"APP_ENV must be one of {sorted(VALID_ENVS)}, got {self.app_env!r}")
        if self.provider_mode not in VALID_PROVIDERS:
            raise ValueError(
                f"PROVIDER_MODE must be one of {sorted(VALID_PROVIDERS)}, "
                f"got {self.provider_mode!r}"
            )
        if not math.isfinite(self.escalation_threshold) or not (
            0.0 <= self.escalation_threshold <= 1.0
        ):
            raise ValueError("ESCALATION_THRESHOLD must be a finite float in [0.0, 1.0].")
        if self.app_env == "production":
            if len(self.api_key.strip()) < MIN_PRODUCTION_API_KEY_LEN:
                raise ValueError(
                    "In production, API_KEY must be set to at least "
                    f"{MIN_PRODUCTION_API_KEY_LEN} characters."
                )
            if self.provider_mode == "deterministic":
                raise ValueError(
                    "PROVIDER_MODE='deterministic' is not permitted in production."
                )
        if "*" in self.cors_allowed_origins:
            raise ValueError("Wildcard '*' is not allowed in CORS_ALLOWED_ORIGINS.")
        if not self.database_url.startswith("sqlite"):
            raise ValueError(
                "Only SQLite DATABASE_URL values are supported in this verified baseline "
                "(e.g., sqlite:///./audit.db)."
            )

    @classmethod
    def from_env(cls, env_file: Optional[str] = ".env") -> "Settings":
        if env_file:
            load_dotenv(env_file, override=False)
        instance = cls(
            api_key=os.getenv("API_KEY", "").strip(),
            app_env=os.getenv("APP_ENV", "development").strip().lower(),
            database_url=os.getenv("DATABASE_URL", "sqlite:///./audit.db").strip(),
            provider_mode=os.getenv("PROVIDER_MODE", "openrouter").strip().lower(),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
            openrouter_model=os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini").strip(),
            openrouter_base_url=os.getenv(
                "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
            )
            .strip()
            .rstrip("/"),
            provider_timeout_seconds=_parse_float(
                os.getenv("PROVIDER_TIMEOUT_SECONDS"),
                30.0,
                "PROVIDER_TIMEOUT_SECONDS",
                0.5,
                120.0,
            ),
            escalation_threshold=_parse_float(
                os.getenv("ESCALATION_THRESHOLD"),
                0.75,
                "ESCALATION_THRESHOLD",
                0.0,
                1.0,
            ),
            store_raw_prompt=_parse_bool(os.getenv("STORE_RAW_PROMPT"), False),
            store_raw_context=_parse_bool(os.getenv("STORE_RAW_CONTEXT"), False),
            cors_allowed_origins=_parse_origins(os.getenv("CORS_ALLOWED_ORIGINS")),
            max_request_bytes=_parse_int(
                os.getenv("MAX_REQUEST_BYTES"), 32768, "MAX_REQUEST_BYTES", 256
            ),
            max_prompt_chars=_parse_int(
                os.getenv("MAX_PROMPT_CHARS"), 4000, "MAX_PROMPT_CHARS", 1
            ),
            max_context_bytes=_parse_int(
                os.getenv("MAX_CONTEXT_BYTES"), 16384, "MAX_CONTEXT_BYTES", 2
            ),
            max_provider_response_bytes=_parse_int(
                os.getenv("MAX_PROVIDER_RESPONSE_BYTES"),
                65536,
                "MAX_PROVIDER_RESPONSE_BYTES",
                128,
            ),
            auto_migrate=_parse_bool(os.getenv("AUTO_MIGRATE"), False),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )
        instance.validate()
        return instance


settings = Settings.from_env()
