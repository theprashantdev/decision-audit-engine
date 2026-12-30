"""Upgrade audit log to versioned canonical v2 integrity schema with chain_state.

Revision ID: 0002_audit_integrity_v2
Revises: 0001_legacy_baseline
Create Date: 2026-12-30 00:00:00
"""

from datetime import datetime, timezone
import hashlib
from typing import Any, Optional

from alembic import op
import sqlalchemy as sa

revision = "0002_audit_integrity_v2"
down_revision = "0001_legacy_baseline"
branch_labels = None
depends_on = None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_timestamp(raw: Any) -> str:
    if raw is None:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _order_legacy_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []

    by_prev: dict[Optional[str], dict[str, Any]] = {}
    seen_entry_hashes: set[str] = set()
    for row in rows:
        prev_hash = row["prev_hash"]
        entry_hash = row["entry_hash"]
        if entry_hash in seen_entry_hashes:
            raise RuntimeError(
                f"Cannot migrate legacy audit_decisions: duplicate entry_hash {entry_hash}"
            )
        seen_entry_hashes.add(entry_hash)
        if prev_hash in by_prev:
            raise RuntimeError(
                "Cannot migrate legacy audit_decisions: forked or duplicate prev_hash "
                f"detected (prev_hash={prev_hash!r}). Resolve legacy chain forks before upgrading."
            )
        by_prev[prev_hash] = row

    if None not in by_prev:
        raise RuntimeError(
            "Cannot migrate legacy audit_decisions: missing genesis row with prev_hash IS NULL."
        )

    ordered: list[dict[str, Any]] = []
    expected_prev: Optional[str] = None
    while expected_prev in by_prev:
        current = by_prev[expected_prev]
        ordered.append(current)
        expected_prev = current["entry_hash"]
        if len(ordered) > len(rows):
            raise RuntimeError(
                "Cannot migrate legacy audit_decisions: cycle detected in prev_hash."
            )

    if len(ordered) != len(rows):
        raise RuntimeError(
            "Cannot migrate legacy audit_decisions: disconnected or missing intermediate rows "
            f"({len(ordered)} reachable of {len(rows)} total)."
        )
    return ordered


def upgrade() -> None:
    bind = op.get_bind()

    legacy_rows_raw = bind.execute(
        sa.text(
            "SELECT id, prompt, context_json, decision, confidence, reasoning, "
            "escalated, model_used, prev_hash, entry_hash, created_at "
            "FROM audit_decisions ORDER BY created_at ASC, id ASC"
        )
    ).mappings().all()
    ordered_rows = _order_legacy_rows([dict(r) for r in legacy_rows_raw])

    op.create_table(
        "chain_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("head_seq", sa.Integer(), nullable=False),
        sa.Column("head_hash", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_chain_state_singleton"),
        sa.CheckConstraint("head_seq >= 0", name="ck_chain_state_head_seq_nonneg"),
        sa.CheckConstraint(
            "(head_seq = 0 AND head_hash IS NULL) OR (head_seq > 0 AND head_hash IS NOT NULL)",
            name="ck_chain_state_head_consistency",
        ),
    )

    op.create_table(
        "audit_decisions_v2",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=True),
        sa.Column("prompt_sha256", sa.String(length=64), nullable=False),
        sa.Column("prompt_length", sa.Integer(), nullable=False),
        sa.Column("context_json", sa.Text(), nullable=True),
        sa.Column("context_sha256", sa.String(length=64), nullable=True),
        sa.Column("decision", sa.String(length=255), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reasoning", sa.Text(), nullable=False),
        sa.Column("escalated", sa.Boolean(), nullable=False),
        sa.Column("escalation_reason", sa.Text(), nullable=True),
        sa.Column("threshold_used", sa.Float(), nullable=True),
        sa.Column("model_used", sa.String(length=255), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=True),
        sa.Column("entry_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=40), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("seq", name="uq_audit_decisions_seq"),
        sa.UniqueConstraint("prev_hash", name="uq_audit_decisions_prev_hash"),
        sa.UniqueConstraint("entry_hash", name="uq_audit_decisions_entry_hash"),
        sa.CheckConstraint("seq >= 1", name="ck_audit_decisions_seq_pos"),
        sa.CheckConstraint("schema_version IN (1, 2)", name="ck_audit_decisions_schema_ver"),
        sa.CheckConstraint("prompt_length >= 0", name="ck_audit_decisions_prompt_len"),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_audit_decisions_confidence_range",
        ),
        sa.CheckConstraint(
            "threshold_used IS NULL OR (threshold_used >= 0.0 AND threshold_used <= 1.0)",
            name="ck_audit_decisions_threshold_range",
        ),
        sa.CheckConstraint(
            "(seq = 1 AND prev_hash IS NULL) OR (seq > 1 AND prev_hash IS NOT NULL)",
            name="ck_audit_decisions_prev_hash_link",
        ),
    )

    insert_stmt = sa.text(
        "INSERT INTO audit_decisions_v2 ("
        "id, seq, schema_version, prompt, prompt_sha256, prompt_length, "
        "context_json, context_sha256, decision, confidence, reasoning, "
        "escalated, escalation_reason, threshold_used, model_used, "
        "prev_hash, entry_hash, created_at"
        ") VALUES ("
        ":id, :seq, :schema_version, :prompt, :prompt_sha256, :prompt_length, "
        ":context_json, :context_sha256, :decision, :confidence, :reasoning, "
        ":escalated, :escalation_reason, :threshold_used, :model_used, "
        ":prev_hash, :entry_hash, :created_at"
        ")"
    )

    head_seq = 0
    head_hash: Optional[str] = None
    now_iso = datetime.now(timezone.utc).isoformat(timespec="microseconds")

    for seq_idx, row in enumerate(ordered_rows, start=1):
        prompt_text = str(row["prompt"])
        ctx_text = str(row["context_json"]) if row["context_json"] is not None else None
        created_iso = _normalize_timestamp(row["created_at"])
        confidence_val = float(row["confidence"])
        if not (0.0 <= confidence_val <= 1.0):
            raise RuntimeError(
                f"Cannot migrate legacy row {row['id']}: confidence {confidence_val} out of [0, 1]."
            )

        bind.execute(
            insert_stmt,
            {
                "id": str(row["id"]),
                "seq": seq_idx,
                "schema_version": 1,
                "prompt": prompt_text,
                "prompt_sha256": _sha256_text(prompt_text),
                "prompt_length": len(prompt_text),
                "context_json": ctx_text,
                "context_sha256": _sha256_text(ctx_text) if ctx_text is not None else None,
                "decision": str(row["decision"]),
                "confidence": confidence_val,
                "reasoning": str(row["reasoning"]),
                "escalated": bool(row["escalated"]),
                "escalation_reason": None,
                "threshold_used": None,
                "model_used": str(row["model_used"]),
                "prev_hash": row["prev_hash"],
                "entry_hash": str(row["entry_hash"]),
                "created_at": created_iso,
            },
        )
        head_seq = seq_idx
        head_hash = str(row["entry_hash"])
        now_iso = created_iso

    op.drop_table("audit_decisions")
    op.rename_table("audit_decisions_v2", "audit_decisions")
    op.create_index(
        "ix_audit_decisions_escalated_seq",
        "audit_decisions",
        ["escalated", "seq"],
    )

    bind.execute(
        sa.text(
            "INSERT INTO chain_state (id, head_seq, head_hash, updated_at) "
            "VALUES (1, :head_seq, :head_hash, :updated_at)"
        ),
        {"head_seq": head_seq, "head_hash": head_hash, "updated_at": now_iso},
    )


def downgrade() -> None:
    bind = op.get_bind()
    missing_prompt_count = bind.execute(
        sa.text("SELECT COUNT(*) FROM audit_decisions WHERE prompt IS NULL")
    ).scalar_one()
    if missing_prompt_count > 0:
        raise RuntimeError(
            "Cannot downgrade to 0001_legacy_baseline: "
            f"{missing_prompt_count} privacy-minimized row(s) have NULL prompt."
        )

    rows = bind.execute(
        sa.text(
            "SELECT id, prompt, context_json, decision, confidence, reasoning, "
            "escalated, model_used, prev_hash, entry_hash, created_at "
            "FROM audit_decisions ORDER BY seq ASC"
        )
    ).mappings().all()

    op.create_table(
        "audit_decisions_v1",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("context_json", sa.Text(), nullable=True),
        sa.Column("decision", sa.String(length=255), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reasoning", sa.Text(), nullable=False),
        sa.Column("escalated", sa.Boolean(), nullable=True),
        sa.Column("model_used", sa.String(length=255), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=True),
        sa.Column("entry_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )

    insert_v1 = sa.text(
        "INSERT INTO audit_decisions_v1 ("
        "id, prompt, context_json, decision, confidence, reasoning, "
        "escalated, model_used, prev_hash, entry_hash, created_at"
        ") VALUES ("
        ":id, :prompt, :context_json, :decision, :confidence, :reasoning, "
        ":escalated, :model_used, :prev_hash, :entry_hash, :created_at"
        ")"
    )
    for row in rows:
        bind.execute(insert_v1, dict(row))

    op.drop_index("ix_audit_decisions_escalated_seq", table_name="audit_decisions")
    op.drop_table("audit_decisions")
    op.rename_table("audit_decisions_v1", "audit_decisions")
    op.drop_table("chain_state")
