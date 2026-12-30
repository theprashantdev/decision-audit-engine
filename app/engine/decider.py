from dataclasses import dataclass
import json
from typing import Any, Optional, Protocol

import httpx
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import (
    InvalidProviderResponseError,
    ProviderNotConfiguredError,
    ProviderUnavailableError,
)
from app.core.logging import get_logger
from app.engine.schemas import ProviderDecisionOutput, parse_strict_json

logger = get_logger("decider")

SYSTEM_PROMPT = (
    "You are a structured decision engine. Given a prompt and optional context, you must:\n"
    "1. Return a concise decision label (e.g., APPROVE, REJECT, REVIEW).\n"
    "2. Provide an uncalibrated confidence score between 0.0 and 1.0.\n"
    "3. Provide a brief rationale summarizing the stated basis for the decision.\n\n"
    "Respond ONLY with a JSON object containing exact keys:\n"
    '{"decision": "...", "confidence": 0.90, "reasoning": "..."}'
)


@dataclass(frozen=True)
class ProviderResult:
    output: ProviderDecisionOutput
    model_used: str


class DecisionProvider(Protocol):
    async def decide(self, prompt: str, context: Optional[dict[str, Any]]) -> ProviderResult:
        ...


def validate_openrouter_envelope(raw_body: bytes, max_bytes: int) -> ProviderDecisionOutput:
    if len(raw_body) > max_bytes:
        raise InvalidProviderResponseError(
            "Decision provider response exceeded maximum allowed size."
        )
    try:
        envelope = parse_strict_json(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise InvalidProviderResponseError(
            "Decision provider returned invalid JSON."
        ) from exc

    if not isinstance(envelope, dict):
        raise InvalidProviderResponseError("Decision provider response envelope must be an object.")

    choices = envelope.get("choices")
    if not isinstance(choices, list) or len(choices) == 0:
        raise InvalidProviderResponseError("Decision provider response missing choices.")

    first = choices[0]
    if not isinstance(first, dict):
        raise InvalidProviderResponseError("Decision provider choice entry must be an object.")

    message = first.get("message")
    if not isinstance(message, dict):
        raise InvalidProviderResponseError("Decision provider choice missing message object.")

    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise InvalidProviderResponseError("Decision provider message content must be a string.")

    try:
        parsed_decision = parse_strict_json(content)
    except (json.JSONDecodeError, ValueError) as exc:
        raise InvalidProviderResponseError(
            "Decision provider content was not valid strict JSON."
        ) from exc

    if not isinstance(parsed_decision, dict):
        raise InvalidProviderResponseError("Decision provider content must be a JSON object.")

    try:
        validated = ProviderDecisionOutput(**parsed_decision)
    except ValidationError as exc:
        raise InvalidProviderResponseError(
            "Decision provider output failed schema validation."
        ) from exc

    return validated


class OpenRouterProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._max_response_bytes = max_response_bytes

    async def decide(self, prompt: str, context: Optional[dict[str, Any]]) -> ProviderResult:
        if not self._api_key:
            raise ProviderNotConfiguredError("OPENROUTER_API_KEY is not configured.")

        context_str = (
            json.dumps(context, sort_keys=True, ensure_ascii=False)
            if context is not None
            else "No additional context."
        )
        user_message = f"Prompt: {prompt}\n\nContext:\n{context_str}"
        endpoint = f"{self._base_url}/chat/completions"

        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                async with client.stream(
                    "POST",
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self._model,
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_message},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                    },
                ) as response:
                    if response.status_code >= 400:
                        logger.warning(
                            "provider_http_error",
                            extra={"fields": {"status_code": response.status_code}},
                        )
                        raise ProviderUnavailableError()

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self._max_response_bytes:
                            raise InvalidProviderResponseError(
                                "Decision provider response exceeded maximum allowed size."
                            )
                        chunks.append(chunk)
                    raw_body = b"".join(chunks)
        except httpx.TimeoutException as exc:
            logger.warning("provider_timeout")
            raise ProviderUnavailableError("Decision provider request timed out.") from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "provider_network_error",
                extra={"fields": {"error": type(exc).__name__}},
            )
            raise ProviderUnavailableError() from exc

        validated = validate_openrouter_envelope(raw_body, self._max_response_bytes)
        return ProviderResult(output=validated, model_used=self._model)


class DeterministicOfflineProvider:
    """Credential-free synthetic provider for offline tests and demonstrations only.

    Outputs are rule-based and deterministic; they are NOT evidence of real AI accuracy.
    """

    MODEL_LABEL = "offline/deterministic-demo-v1"

    async def decide(self, prompt: str, context: Optional[dict[str, Any]]) -> ProviderResult:
        lower = prompt.lower()
        ctx = context or {}
        score_hint = ctx.get("synthetic_score")

        if isinstance(score_hint, (int, float)) and not isinstance(score_hint, bool):
            confidence = max(0.0, min(1.0, float(score_hint)))
            decision = "APPROVE" if confidence >= 0.75 else "REVIEW"
            rationale = (
                "Deterministic offline rule based on synthetic_score input "
                "(not generated by a real language model)."
            )
        elif "reject" in lower or "deny" in lower:
            decision = "REJECT"
            confidence = 0.88
            rationale = (
                "Deterministic offline rule matched synthetic keyword 'reject'/'deny' "
                "(not generated by a real language model)."
            )
        elif "ambiguous" in lower or "uncertain" in lower or "risky" in lower:
            decision = "REVIEW"
            confidence = 0.42
            rationale = (
                "Deterministic offline rule matched synthetic uncertainty keyword "
                "(not generated by a real language model)."
            )
        else:
            decision = "APPROVE"
            confidence = 0.91
            rationale = (
                "Deterministic offline default rule for synthetic demonstration "
                "(not generated by a real language model)."
            )

        output = ProviderDecisionOutput(
            decision=decision,
            confidence=confidence,
            reasoning=rationale,
        )
        return ProviderResult(output=output, model_used=self.MODEL_LABEL)


def build_provider(cfg: Settings) -> DecisionProvider:
    if cfg.provider_mode == "deterministic":
        return DeterministicOfflineProvider()
    return OpenRouterProvider(
        api_key=cfg.openrouter_api_key,
        model=cfg.openrouter_model,
        base_url=cfg.openrouter_base_url,
        timeout_seconds=cfg.provider_timeout_seconds,
        max_response_bytes=cfg.max_provider_response_bytes,
    )
