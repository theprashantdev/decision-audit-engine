from typing import Any, Optional

from pydantic import BaseModel, Field, validator

from app.engine.schemas import _validate_non_empty_str, validate_optional_threshold


class DecisionRequest(BaseModel):
    prompt: str = Field(..., description="Decision prompt text.")
    context: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional structured context object.",
    )
    threshold: Optional[float] = Field(
        default=None,
        description="Optional escalation threshold in [0.0, 1.0]. Explicit 0.0 is honored.",
    )

    class Config:
        extra = "forbid"

    @validator("prompt", pre=True)
    def validate_prompt(cls, value: Any) -> str:
        return _validate_non_empty_str(value, "prompt", 100_000)

    @validator("context", pre=True)
    def validate_context(cls, value: Any) -> Optional[dict[str, Any]]:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("context must be a JSON object.")
        return value

    @validator("threshold", pre=True)
    def validate_threshold(cls, value: Any) -> Optional[float]:
        return validate_optional_threshold(value)


class DecisionResponse(BaseModel):
    decision: str
    confidence: float = Field(
        ...,
        description="Uncalibrated model-supplied confidence score in [0.0, 1.0].",
    )
    reasoning: str = Field(
        ...,
        description="Model-provided rationale (not proof of internal model reasoning).",
    )
    escalated: bool
    escalation_reason: Optional[str]
    threshold_used: float
    audit_id: str
    seq: int
    prompt_sha256: str
    context_sha256: Optional[str]
    prev_hash: Optional[str]
    entry_hash: str
    model_used: str
    timestamp: str


class AuditRecordResponse(BaseModel):
    id: str
    seq: int
    schema_version: int
    prompt: Optional[str]
    prompt_sha256: str
    prompt_length: int
    context: Optional[dict[str, Any]]
    context_sha256: Optional[str]
    decision: str
    confidence: float
    reasoning: str
    escalated: bool
    escalation_reason: Optional[str]
    threshold_used: Optional[float]
    model_used: str
    prev_hash: Optional[str]
    entry_hash: str
    created_at: str


class PaginatedAuditResponse(BaseModel):
    items: list[AuditRecordResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    next_offset: Optional[int]


class VerificationIssueResponse(BaseModel):
    code: str
    seq: Optional[int]
    audit_id: Optional[str]
    detail: str


class ChainVerificationResponse(BaseModel):
    valid: bool
    record_count: int
    head_seq: int
    head_hash: Optional[str]
    legacy_v1_count: int
    checkpoint_verified: Optional[bool]
    checkpoint_mode: Optional[str]
    errors: list[VerificationIssueResponse]
    limitations: list[str]


class CheckpointResponse(BaseModel):
    schema_version: int
    head_seq: int
    head_hash: Optional[str]
    record_count: int
    exported_at: str
    note: str
