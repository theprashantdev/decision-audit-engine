from dataclasses import dataclass
import random
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from app.core.errors import ChainStateInconsistentError, PersistenceError
from app.core.logging import get_logger
from app.db.integrity import (
    CHAIN_LIMITATIONS,
    RECORD_SCHEMA_VERSION,
    build_canonical_payload_v2,
    canonical_json,
    compute_entry_hash_v2,
    compute_legacy_entry_hash_v1,
    is_valid_sha256_hex,
    normalize_float,
    sha256_text,
    utc_now_iso,
)
from app.db.models import AuditDecision, ChainState

logger = get_logger("repository")

MAX_BUSY_RETRIES = 6
VERIFY_BATCH_SIZE = 500


@dataclass(frozen=True)
class AuditRecordView:
    id: str
    seq: int
    schema_version: int
    prompt: Optional[str]
    prompt_sha256: str
    prompt_length: int
    context: Optional[Any]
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


@dataclass(frozen=True)
class VerificationIssue:
    code: str
    seq: Optional[int]
    audit_id: Optional[str]
    detail: str


@dataclass(frozen=True)
class VerificationResult:
    valid: bool
    record_count: int
    head_seq: int
    head_hash: Optional[str]
    legacy_v1_count: int
    checkpoint_verified: Optional[bool]
    checkpoint_mode: Optional[str]
    errors: list[VerificationIssue]
    limitations: list[str]


@dataclass(frozen=True)
class CheckpointData:
    schema_version: int
    head_seq: int
    head_hash: Optional[str]
    record_count: int
    exported_at: str
    note: str


def _row_to_view(row: Any) -> AuditRecordView:
    import json

    parsed_ctx: Optional[Any] = None
    if row["context_json"] is not None:
        parsed_ctx = json.loads(row["context_json"])
    return AuditRecordView(
        id=str(row["id"]),
        seq=int(row["seq"]),
        schema_version=int(row["schema_version"]),
        prompt=row["prompt"],
        prompt_sha256=str(row["prompt_sha256"]),
        prompt_length=int(row["prompt_length"]),
        context=parsed_ctx,
        context_sha256=row["context_sha256"],
        decision=str(row["decision"]),
        confidence=float(row["confidence"]),
        reasoning=str(row["reasoning"]),
        escalated=bool(row["escalated"]),
        escalation_reason=row["escalation_reason"],
        threshold_used=(
            float(row["threshold_used"]) if row["threshold_used"] is not None else None
        ),
        model_used=str(row["model_used"]),
        prev_hash=row["prev_hash"],
        entry_hash=str(row["entry_hash"]),
        created_at=str(row["created_at"]),
    )


def _is_busy_error(exc: OperationalError) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database is busy" in msg or "sqlite_busy" in msg


def append_decision(
    engine: Engine,
    *,
    prompt: str,
    context: Optional[dict[str, Any]],
    decision: str,
    confidence: float,
    reasoning: str,
    escalated: bool,
    escalation_reason: Optional[str],
    threshold_used: float,
    model_used: str,
    store_raw_prompt: bool,
    store_raw_context: bool,
    after_insert_hook: Optional[Callable[[], None]] = None,
) -> AuditRecordView:
    """Atomically append a decision inside a serialized BEGIN IMMEDIATE transaction."""
    prompt_sha256 = sha256_text(prompt)
    prompt_length = len(prompt)
    stored_prompt = prompt if store_raw_prompt else None

    canonical_ctx: Optional[str] = canonical_json(context) if context is not None else None
    context_sha256 = sha256_text(canonical_ctx) if canonical_ctx is not None else None
    stored_context = canonical_ctx if store_raw_context else None

    confidence_norm = normalize_float(confidence)
    threshold_norm = normalize_float(threshold_used)
    audit_id = f"aud_{uuid.uuid4().hex[:20]}"

    for attempt in range(MAX_BUSY_RETRIES):
        try:
            with engine.connect().execution_options(sqlite_begin_immediate=True) as conn:
                with conn.begin():
                    state_row = conn.execute(
                        select(ChainState.head_seq, ChainState.head_hash).where(
                            ChainState.id == 1
                        )
                    ).mappings().first()
                    if state_row is None:
                        raise PersistenceError(
                            "Database schema is not initialized. Run migrations first."
                        )

                    old_head_seq = int(state_row["head_seq"])
                    prev_hash: Optional[str] = state_row["head_hash"]
                    next_seq = old_head_seq + 1
                    created_at = utc_now_iso()

                    payload = build_canonical_payload_v2(
                        seq=next_seq,
                        audit_id=audit_id,
                        prev_hash=prev_hash,
                        created_at=created_at,
                        prompt_sha256=prompt_sha256,
                        prompt_length=prompt_length,
                        context_sha256=context_sha256,
                        decision=decision,
                        confidence=confidence_norm,
                        reasoning=reasoning,
                        escalated=escalated,
                        escalation_reason=escalation_reason,
                        threshold_used=threshold_norm,
                        model_used=model_used,
                    )
                    entry_hash = compute_entry_hash_v2(payload)

                    record_values: dict[str, Any] = {
                        "id": audit_id,
                        "seq": next_seq,
                        "schema_version": RECORD_SCHEMA_VERSION,
                        "prompt": stored_prompt,
                        "prompt_sha256": prompt_sha256,
                        "prompt_length": prompt_length,
                        "context_json": stored_context,
                        "context_sha256": context_sha256,
                        "decision": decision,
                        "confidence": confidence_norm,
                        "reasoning": reasoning,
                        "escalated": escalated,
                        "escalation_reason": escalation_reason,
                        "threshold_used": threshold_norm,
                        "model_used": model_used,
                        "prev_hash": prev_hash,
                        "entry_hash": entry_hash,
                        "created_at": created_at,
                    }
                    conn.execute(insert(AuditDecision).values(**record_values))

                    if after_insert_hook is not None:
                        after_insert_hook()

                    upd = conn.execute(
                        update(ChainState)
                        .where(ChainState.id == 1, ChainState.head_seq == old_head_seq)
                        .values(
                            head_seq=next_seq,
                            head_hash=entry_hash,
                            updated_at=created_at,
                        )
                    )
                    if upd.rowcount != 1:
                        raise PersistenceError("Concurrent chain state update detected.")

            return AuditRecordView(
                id=audit_id,
                seq=next_seq,
                schema_version=RECORD_SCHEMA_VERSION,
                prompt=stored_prompt,
                prompt_sha256=prompt_sha256,
                prompt_length=prompt_length,
                context=context if store_raw_context else None,
                context_sha256=context_sha256,
                decision=decision,
                confidence=confidence_norm,
                reasoning=reasoning,
                escalated=escalated,
                escalation_reason=escalation_reason,
                threshold_used=threshold_norm,
                model_used=model_used,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                created_at=created_at,
            )
        except OperationalError as exc:
            if _is_busy_error(exc) and attempt < MAX_BUSY_RETRIES - 1:
                time.sleep(0.02 * (2**attempt) + random.uniform(0.0, 0.02))
                continue
            logger.error("database_operational_error", extra={"fields": {"attempt": attempt + 1}})
            raise PersistenceError() from exc
        except (IntegrityError, SQLAlchemyError) as exc:
            logger.error(
                "database_persistence_error",
                extra={"fields": {"error": type(exc).__name__}},
            )
            raise PersistenceError() from exc

    raise PersistenceError()


def get_record_by_id(engine: Engine, audit_id: str) -> Optional[AuditRecordView]:
    with engine.connect() as conn:
        row = conn.execute(
            select(AuditDecision).where(AuditDecision.id == audit_id)
        ).mappings().first()
    if row is None:
        return None
    return _row_to_view(row)


def list_records(
    engine: Engine,
    *,
    limit: int,
    offset: int,
    escalated_only: bool = False,
) -> tuple[list[AuditRecordView], int]:
    stmt = select(AuditDecision)
    count_stmt = select(func.count()).select_from(AuditDecision)
    if escalated_only:
        stmt = stmt.where(AuditDecision.escalated.is_(True))
        count_stmt = count_stmt.where(AuditDecision.escalated.is_(True))

    stmt = stmt.order_by(AuditDecision.seq.desc()).limit(limit).offset(offset)
    with engine.connect() as conn:
        total = int(conn.execute(count_stmt).scalar_one())
        rows = conn.execute(stmt).mappings().all()
    return [_row_to_view(r) for r in rows], total


def export_checkpoint(engine: Engine) -> CheckpointData:
    with engine.connect() as conn:
        state_row = conn.execute(
            select(ChainState.head_seq, ChainState.head_hash).where(ChainState.id == 1)
        ).mappings().first()
        if state_row is None:
            raise PersistenceError("Database schema is not initialized. Run migrations first.")

        state_seq = int(state_row["head_seq"])
        state_hash: Optional[str] = state_row["head_hash"]

        count = int(conn.execute(select(func.count()).select_from(AuditDecision)).scalar_one())
        top_row = conn.execute(
            select(AuditDecision.seq, AuditDecision.entry_hash)
            .order_by(AuditDecision.seq.desc())
            .limit(1)
        ).mappings().first()

        actual_seq = int(top_row["seq"]) if top_row is not None else 0
        actual_hash: Optional[str] = str(top_row["entry_hash"]) if top_row is not None else None

        if state_seq != actual_seq or state_hash != actual_hash or count != actual_seq:
            raise ChainStateInconsistentError(
                "Chain state does not match stored audit records; run verification."
            )

    return CheckpointData(
        schema_version=RECORD_SCHEMA_VERSION,
        head_seq=state_seq,
        head_hash=state_hash,
        record_count=count,
        exported_at=utc_now_iso(),
        note=(
            "Retain this checkpoint outside the audit database to detect full history "
            "replacement, rollback, or truncation."
        ),
    )


def verify_chain(
    engine: Engine,
    *,
    expected_head_seq: Optional[int] = None,
    expected_head_hash: Optional[str] = None,
    mode: str = "exact",
) -> VerificationResult:
    if (expected_head_seq is None) != (expected_head_hash is None):
        raise ValueError("Both expected_head_seq and expected_head_hash must be provided together.")
    if mode not in {"exact", "prefix"}:
        raise ValueError("mode must be 'exact' or 'prefix'.")
    if expected_head_seq is not None and expected_head_seq < 0:
        raise ValueError("expected_head_seq must be >= 0.")
    if expected_head_hash is not None and expected_head_seq != 0:
        if not is_valid_sha256_hex(expected_head_hash.lower()):
            raise ValueError("expected_head_hash must be a 64-character lowercase hex SHA-256.")

    issues: list[VerificationIssue] = []
    expected_seq = 1
    prev_entry_hash: Optional[str] = None
    record_count = 0
    legacy_v1_count = 0
    checkpoint_row_hash: Optional[str] = None
    checkpoint_row_seen = False

    with engine.connect() as conn:
        state_row = conn.execute(
            select(ChainState.head_seq, ChainState.head_hash).where(ChainState.id == 1)
        ).mappings().first()

        last_seq_cursor: Optional[int] = None
        while True:
            query = select(AuditDecision).order_by(AuditDecision.seq.asc()).limit(VERIFY_BATCH_SIZE)
            if last_seq_cursor is not None:
                query = query.where(AuditDecision.seq > last_seq_cursor)
            batch = conn.execute(query).mappings().all()
            if not batch:
                break

            for row in batch:
                record_count += 1
                seq = int(row["seq"])
                audit_id = str(row["id"])
                last_seq_cursor = seq

                if seq != expected_seq:
                    issues.append(
                        VerificationIssue(
                            code="sequence_gap_or_order",
                            seq=seq,
                            audit_id=audit_id,
                            detail=f"Expected seq {expected_seq}, found seq {seq}.",
                        )
                    )
                expected_seq = seq + 1

                if row["prev_hash"] != prev_entry_hash:
                    issues.append(
                        VerificationIssue(
                            code="prev_hash_mismatch",
                            seq=seq,
                            audit_id=audit_id,
                            detail="Record prev_hash does not match preceding record entry_hash.",
                        )
                    )

                schema_version = int(row["schema_version"])
                if schema_version == 1:
                    legacy_v1_count += 1
                    raw_prompt = row["prompt"]
                    if raw_prompt is None:
                        issues.append(
                            VerificationIssue(
                                code="legacy_prompt_missing",
                                seq=seq,
                                audit_id=audit_id,
                                detail="Legacy v1 record cannot be verified without stored prompt.",
                            )
                        )
                    else:
                        recomputed = compute_legacy_entry_hash_v1(
                            audit_id=audit_id,
                            decision=str(row["decision"]),
                            confidence=float(row["confidence"]),
                            prompt=str(raw_prompt),
                            prev_hash=row["prev_hash"],
                        )
                        if recomputed != str(row["entry_hash"]):
                            issues.append(
                                VerificationIssue(
                                    code="entry_hash_mismatch",
                                    seq=seq,
                                    audit_id=audit_id,
                                    detail="Legacy v1 entry_hash does not match recomputed digest.",
                                )
                            )
                elif schema_version == RECORD_SCHEMA_VERSION:
                    if row["threshold_used"] is None:
                        issues.append(
                            VerificationIssue(
                                code="missing_threshold_used",
                                seq=seq,
                                audit_id=audit_id,
                                detail="v2 record is missing threshold_used.",
                            )
                        )
                    else:
                        payload = build_canonical_payload_v2(
                            seq=seq,
                            audit_id=audit_id,
                            prev_hash=row["prev_hash"],
                            created_at=str(row["created_at"]),
                            prompt_sha256=str(row["prompt_sha256"]),
                            prompt_length=int(row["prompt_length"]),
                            context_sha256=row["context_sha256"],
                            decision=str(row["decision"]),
                            confidence=float(row["confidence"]),
                            reasoning=str(row["reasoning"]),
                            escalated=bool(row["escalated"]),
                            escalation_reason=row["escalation_reason"],
                            threshold_used=float(row["threshold_used"]),
                            model_used=str(row["model_used"]),
                        )
                        recomputed = compute_entry_hash_v2(payload)
                        if recomputed != str(row["entry_hash"]):
                            issues.append(
                                VerificationIssue(
                                    code="entry_hash_mismatch",
                                    seq=seq,
                                    audit_id=audit_id,
                                    detail="Record entry_hash does not match canonical v2 digest.",
                                )
                            )
                else:
                    issues.append(
                        VerificationIssue(
                            code="unsupported_schema_version",
                            seq=seq,
                            audit_id=audit_id,
                            detail=f"Unsupported schema_version {schema_version}.",
                        )
                    )

                if row["prompt"] is not None:
                    raw_prompt_str = str(row["prompt"])
                    if sha256_text(raw_prompt_str) != str(row["prompt_sha256"]):
                        issues.append(
                            VerificationIssue(
                                code="prompt_hash_mismatch",
                                seq=seq,
                                audit_id=audit_id,
                                detail="Stored prompt does not match prompt_sha256.",
                            )
                        )
                    if len(raw_prompt_str) != int(row["prompt_length"]):
                        issues.append(
                            VerificationIssue(
                                code="prompt_length_mismatch",
                                seq=seq,
                                audit_id=audit_id,
                                detail="Stored prompt length does not match prompt_length.",
                            )
                        )

                if row["context_json"] is not None:
                    raw_ctx_str = str(row["context_json"])
                    if row["context_sha256"] is None or sha256_text(raw_ctx_str) != str(
                        row["context_sha256"]
                    ):
                        issues.append(
                            VerificationIssue(
                                code="context_hash_mismatch",
                                seq=seq,
                                audit_id=audit_id,
                                detail="Stored context_json does not match context_sha256.",
                            )
                        )

                if expected_head_seq is not None and seq == expected_head_seq:
                    checkpoint_row_seen = True
                    checkpoint_row_hash = str(row["entry_hash"])

                prev_entry_hash = str(row["entry_hash"])

        actual_head_seq = last_seq_cursor or 0
        actual_head_hash = prev_entry_hash

        if state_row is None:
            issues.append(
                VerificationIssue(
                    code="chain_state_missing",
                    seq=None,
                    audit_id=None,
                    detail="chain_state singleton row is missing.",
                )
            )
        else:
            state_seq = int(state_row["head_seq"])
            state_hash: Optional[str] = state_row["head_hash"]
            if state_seq != actual_head_seq or state_hash != actual_head_hash:
                issues.append(
                    VerificationIssue(
                        code="chain_state_mismatch",
                        seq=state_seq,
                        audit_id=None,
                        detail=(
                            f"chain_state ({state_seq}, {state_hash}) does not match "
                            f"observed log head ({actual_head_seq}, {actual_head_hash})."
                        ),
                    )
                )

    checkpoint_verified: Optional[bool] = None
    checkpoint_mode: Optional[str] = None
    if expected_head_seq is not None and expected_head_hash is not None:
        checkpoint_mode = mode
        target_hash = expected_head_hash.lower()
        if mode == "exact":
            if expected_head_seq == 0:
                ok = actual_head_seq == 0 and actual_head_hash is None and target_hash == ""
            else:
                ok = actual_head_seq == expected_head_seq and actual_head_hash == target_hash
            checkpoint_verified = ok
            if not ok:
                issues.append(
                    VerificationIssue(
                        code="checkpoint_mismatch",
                        seq=actual_head_seq,
                        audit_id=None,
                        detail=(
                            f"Observed head ({actual_head_seq}, {actual_head_hash}) does not "
                            f"match expected exact checkpoint ({expected_head_seq}, {target_hash})."
                        ),
                    )
                )
        else:
            if expected_head_seq == 0:
                ok = target_hash == ""
            else:
                ok = (
                    actual_head_seq >= expected_head_seq
                    and checkpoint_row_seen
                    and checkpoint_row_hash == target_hash
                )
            checkpoint_verified = ok
            if not ok:
                issues.append(
                    VerificationIssue(
                        code="checkpoint_mismatch",
                        seq=expected_head_seq,
                        audit_id=None,
                        detail=(
                            "Observed log does not preserve expected prefix checkpoint "
                            f"({expected_head_seq}, {target_hash})."
                        ),
                    )
                )

    return VerificationResult(
        valid=len(issues) == 0,
        record_count=record_count,
        head_seq=actual_head_seq,
        head_hash=actual_head_hash,
        legacy_v1_count=legacy_v1_count,
        checkpoint_verified=checkpoint_verified,
        checkpoint_mode=checkpoint_mode,
        errors=issues,
        limitations=CHAIN_LIMITATIONS,
    )
