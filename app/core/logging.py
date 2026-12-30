import json
import logging
import re
from typing import Any

REDACTED = "[REDACTED]"

SENSITIVE_KEY_NAMES = {
    "authorization",
    "x-api-key",
    "api_key",
    "apikey",
    "openrouter_api_key",
    "token",
    "secret",
    "secret_key",
    "password",
    "prompt",
    "context",
    "context_json",
}

_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")


def redact_text(value: str) -> str:
    text = _BEARER_RE.sub(r"\1" + REDACTED, value)
    text = _SK_KEY_RE.sub(REDACTED, text)
    return text


def redact_mapping(data: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, val in data.items():
        if key.lower() in SENSITIVE_KEY_NAMES:
            sanitized[key] = REDACTED
        elif isinstance(val, dict):
            sanitized[key] = redact_mapping(val)
        elif isinstance(val, str):
            sanitized[key] = redact_text(val)
        else:
            sanitized[key] = val
    return sanitized


class RedactingJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload["fields"] = redact_mapping(extra_fields)
        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Error"
        return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("audit_engine")
    if root.handlers:
        root.setLevel(getattr(logging, level.upper(), logging.INFO))
        return
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingJsonFormatter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"audit_engine.{name}")
