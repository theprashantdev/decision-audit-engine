import math
from typing import Optional

from app.engine.schemas import _validate_strict_unit_float


def resolve_threshold(explicit_threshold: Optional[float], default_threshold: float) -> float:
    """Resolve escalation threshold while preserving explicit 0.0."""
    chosen = explicit_threshold if explicit_threshold is not None else default_threshold
    return _validate_strict_unit_float(chosen, "threshold")


def should_escalate(
    confidence: float,
    threshold: Optional[float] = None,
    default: float = 0.75,
) -> bool:
    """Escalate strictly when confidence < resolved threshold.

    When threshold == 0.0, no valid confidence in [0.0, 1.0] triggers escalation.
    When threshold == 1.0, any confidence strictly below 1.0 triggers escalation.
    """
    conf = _validate_strict_unit_float(confidence, "confidence")
    limit = resolve_threshold(threshold, default)
    return conf < limit


def escalation_reason(confidence: float, threshold: float) -> str:
    conf = _validate_strict_unit_float(confidence, "confidence")
    limit = _validate_strict_unit_float(threshold, "threshold")
    gap = limit - conf
    if not math.isfinite(gap) or gap <= 0.0:
        raise ValueError("escalation_reason requires confidence strictly below threshold.")
    if gap > 0.3:
        return (
            f"Uncalibrated confidence score critically below threshold "
            f"({conf:.2f} < {limit:.2f}). Human review required."
        )
    if gap > 0.15:
        return (
            f"Uncalibrated confidence score below threshold "
            f"({conf:.2f} < {limit:.2f}). Flagged for review."
        )
    return (
        f"Uncalibrated confidence score marginally below threshold "
        f"({conf:.2f} < {limit:.2f}). Soft escalation."
    )
