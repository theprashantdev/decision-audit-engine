import json
import math
from typing import Any, Optional

from pydantic import BaseModel, Field, validator

MAX_DECISION_CHARS = 255
MAX_REASONING_CHARS = 4000


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def parse_strict_json(raw_text: str) -> Any:
    return json.loads(raw_text, parse_constant=_reject_json_constant)


def _validate_strict_unit_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a JSON number (not boolean or string).")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{field_name} must be finite and within [0.0, 1.0].")
    return 0.0 if fval == 0.0 else fval


def _validate_non_empty_str(value: Any, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty.")
    if len(stripped) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length of {max_len} characters.")
    if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in stripped):
        raise ValueError(f"{field_name} contains disallowed control characters.")
    return stripped


class ProviderDecisionOutput(BaseModel):
    """Strictly validated output returned by a decision provider."""

    decision: str
    confidence: float = Field(
        ...,
        description="Uncalibrated model-supplied confidence score in [0.0, 1.0].",
    )
    reasoning: str = Field(
        ...,
        description="Model-provided rationale (not proof of internal model reasoning).",
    )

    class Config:
        extra = "forbid"

    @validator("decision", pre=True)
    def validate_decision(cls, value: Any) -> str:
        return _validate_non_empty_str(value, "decision", MAX_DECISION_CHARS)

    @validator("confidence", pre=True)
    def validate_confidence(cls, value: Any) -> float:
        return _validate_strict_unit_float(value, "confidence")

    @validator("reasoning", pre=True)
    def validate_reasoning(cls, value: Any) -> str:
        return _validate_non_empty_str(value, "reasoning", MAX_REASONING_CHARS)


def validate_optional_threshold(value: Any) -> Optional[float]:
    if value is None:
        return None
    return _validate_strict_unit_float(value, "threshold")
