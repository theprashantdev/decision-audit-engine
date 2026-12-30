from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Optional

RECORD_SCHEMA_VERSION = 2

CHAIN_LIMITATIONS: list[str] = [
    "A SHA-256 hash chain in a mutable database is tamper-evident, not immutable.",
    "Without an independently retained trusted checkpoint (head_seq and head_hash stored "
    "outside the database), an actor with write access can rewrite or truncate the entire "
    "history and produce a self-consistent chain.",
    "Legacy schema_version=1 records only hash {id, decision, confidence, prompt} plus "
    "prev_hash; modifications to other v1 fields are not covered by the v1 digest.",
]


def normalize_float(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Expected a finite numeric value.")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError("Numeric value must be finite.")
    return 0.0 if fval == 0.0 else fval


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def normalize_utc_iso(raw: Any) -> str:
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


def canonical_json(data: Any) -> str:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_canonical_payload_v2(
    *,
    seq: int,
    audit_id: str,
    prev_hash: Optional[str],
    created_at: str,
    prompt_sha256: str,
    prompt_length: int,
    context_sha256: Optional[str],
    decision: str,
    confidence: float,
    reasoning: str,
    escalated: bool,
    escalation_reason: Optional[str],
    threshold_used: float,
    model_used: str,
) -> dict[str, Any]:
    return {
        "schema_version": RECORD_SCHEMA_VERSION,
        "seq": int(seq),
        "id": audit_id,
        "prev_hash": prev_hash,
        "created_at": created_at,
        "prompt_sha256": prompt_sha256,
        "prompt_length": int(prompt_length),
        "context_sha256": context_sha256,
        "decision": decision,
        "confidence": normalize_float(confidence),
        "reasoning": reasoning,
        "escalated": bool(escalated),
        "escalation_reason": escalation_reason,
        "threshold_used": normalize_float(threshold_used),
        "model_used": model_used,
    }


def compute_entry_hash_v2(payload: dict[str, Any]) -> str:
    return sha256_text(canonical_json(payload))


def compute_legacy_entry_hash_v1(
    *,
    audit_id: str,
    decision: str,
    confidence: float,
    prompt: str,
    prev_hash: Optional[str],
) -> str:
    data = {
        "id": audit_id,
        "decision": decision,
        "confidence": confidence,
        "prompt": prompt,
    }
    payload = json.dumps(data, sort_keys=True, default=str) + (prev_hash or "")
    return sha256_text(payload)


def is_valid_sha256_hex(value: str) -> bool:
    if len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value)
