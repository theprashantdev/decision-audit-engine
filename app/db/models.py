from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ChainState(Base):
    __tablename__ = "chain_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_chain_state_singleton"),
        CheckConstraint("head_seq >= 0", name="ck_chain_state_head_seq_nonneg"),
        CheckConstraint(
            "(head_seq = 0 AND head_hash IS NULL) OR (head_seq > 0 AND head_hash IS NOT NULL)",
            name="ck_chain_state_head_consistency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    head_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    head_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class AuditDecision(Base):
    __tablename__ = "audit_decisions"
    __table_args__ = (
        UniqueConstraint("seq", name="uq_audit_decisions_seq"),
        UniqueConstraint("prev_hash", name="uq_audit_decisions_prev_hash"),
        UniqueConstraint("entry_hash", name="uq_audit_decisions_entry_hash"),
        CheckConstraint("seq >= 1", name="ck_audit_decisions_seq_pos"),
        CheckConstraint("schema_version IN (1, 2)", name="ck_audit_decisions_schema_ver"),
        CheckConstraint("prompt_length >= 0", name="ck_audit_decisions_prompt_len"),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_audit_decisions_confidence_range",
        ),
        CheckConstraint(
            "threshold_used IS NULL OR (threshold_used >= 0.0 AND threshold_used <= 1.0)",
            name="ck_audit_decisions_threshold_range",
        ),
        CheckConstraint(
            "(seq = 1 AND prev_hash IS NULL) OR (seq > 1 AND prev_hash IS NOT NULL)",
            name="ck_audit_decisions_prev_hash_link",
        ),
        Index("ix_audit_decisions_escalated_seq", "escalated", "seq"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_length: Mapped[int] = mapped_column(Integer, nullable=False)
    context_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    context_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(255), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    escalated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    escalation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    threshold_used: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    model_used: Mapped[str] = mapped_column(String(255), nullable=False)
    prev_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
