import json
import logging
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.errors import InvalidProviderResponseError, ProviderUnavailableError
from app.core.logging import REDACTED, RedactingJsonFormatter, redact_mapping, redact_text
from app.db.integrity import sha256_text
from app.db.session import create_sqlite_engine
from app.engine.decider import OpenRouterProvider, validate_openrouter_envelope
from app.engine.escalator import escalation_reason, resolve_threshold, should_escalate
from app.engine.schemas import ProviderDecisionOutput
from app.main import create_app
from tests.conftest import AUTH_HEADERS, TEST_API_KEY, StubProvider


@pytest.mark.asyncio
async def test_health_and_openapi_and_security_headers(make_app):
    app = make_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r = await client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert "access-control-allow-origin" not in r.headers

        r_spec = await client.get("/openapi.json")
        assert r_spec.status_code == 200
        spec = r_spec.json()
        assert "/api/decide" in spec["paths"]
        assert "/api/audit/verify" in spec["paths"]
        assert "/api/audit/checkpoint" in spec["paths"]


@pytest.mark.asyncio
async def test_health_reports_503_when_unmigrated(tmp_path, make_settings):
    unmigrated_url = f"sqlite:///{tmp_path / 'empty.db'}"
    engine = create_sqlite_engine(unmigrated_url)
    try:
        app = create_app(make_settings(database_url=unmigrated_url), engine=engine)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.get("/health")
            assert r.status_code == 503
            assert r.json() == {"status": "schema_not_ready"}
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/decide"),
        ("GET", "/api/audit/history/all"),
        ("GET", "/api/audit/escalations/all"),
        ("GET", "/api/audit/verify"),
        ("GET", "/api/audit/checkpoint"),
        ("GET", "/api/audit/aud_12345"),
    ],
)
async def test_all_api_routes_require_auth(make_app, method: str, path: str):
    app = make_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        kw: dict[str, Any] = {"json": {"prompt": "test"}} if method == "POST" else {}
        r_missing = await client.request(method, path, **kw)
        assert r_missing.status_code == 401
        assert r_missing.json()["error"] == "unauthorized"
        assert r_missing.headers.get("www-authenticate") == "Bearer"

        r_wrong = await client.request(method, path, headers={"X-API-Key": "wrong-key"}, **kw)
        assert r_wrong.status_code == 401

        r_empty = await client.request(method, path, headers={"X-API-Key": ""}, **kw)
        assert r_empty.status_code == 401

        r_bad_scheme = await client.request(
            method, path, headers={"Authorization": "Basic abc123"}, **kw
        )
        assert r_bad_scheme.status_code == 401

        r_mismatch = await client.request(
            method,
            path,
            headers={"X-API-Key": TEST_API_KEY, "Authorization": "Bearer different"},
            **kw,
        )
        assert r_mismatch.status_code == 401


@pytest.mark.asyncio
async def test_auth_fails_closed_when_api_key_unconfigured(make_app):
    app = make_app(api_key="")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r = await client.get("/api/audit/history/all", headers={"X-API-Key": "anything"})
        assert r.status_code == 503
        assert r.json()["error"] == "authentication_not_configured"


@pytest.mark.asyncio
async def test_bearer_auth_and_timestamp_consistency(make_app):
    stub = StubProvider(
        output=ProviderDecisionOutput(
            decision="APPROVE", confidence=0.88, reasoning="Synthetic approval rationale."
        )
    )
    app = make_app(provider=stub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_post = await client.post(
            "/api/decide",
            headers={"Authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "Approve synthetic item", "context": {"ticket": "SYN-1"}},
        )
        assert r_post.status_code == 200
        body = r_post.json()
        assert body["audit_id"].startswith("aud_")
        assert body["seq"] == 1
        assert body["prompt_sha256"] == sha256_text("Approve synthetic item")
        assert body["context_sha256"] is not None
        assert body["timestamp"].endswith("+00:00")

        r_get = await client.get(f"/api/audit/{body['audit_id']}", headers=AUTH_HEADERS)
        assert r_get.status_code == 200
        rec = r_get.json()
        assert rec["created_at"] == body["timestamp"]
        assert rec["entry_hash"] == body["entry_hash"]
        assert rec["prompt"] is None
        assert rec["context"] is None


@pytest.mark.asyncio
async def test_opt_in_raw_storage_stores_and_verifies_content(make_app):
    stub = StubProvider(
        output=ProviderDecisionOutput(
            decision="APPROVE", confidence=0.9, reasoning="Synthetic rationale."
        )
    )
    app = make_app(provider=stub, store_raw_prompt=True, store_raw_context=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "Synthetic prompt stored", "context": {"a": 1}},
        )
        assert r.status_code == 200
        audit_id = r.json()["audit_id"]
        rec = (await client.get(f"/api/audit/{audit_id}", headers=AUTH_HEADERS)).json()
        assert rec["prompt"] == "Synthetic prompt stored"
        assert rec["context"] == {"a": 1}

        ver = (await client.get("/api/audit/verify", headers=AUTH_HEADERS)).json()
        assert ver["valid"] is True


@pytest.mark.asyncio
async def test_zero_and_boundary_thresholds(make_app):
    stub = StubProvider(
        output=ProviderDecisionOutput(
            decision="REVIEW", confidence=0.0, reasoning="Zero confidence edge case."
        )
    )
    app = make_app(provider=stub, escalation_threshold=0.75)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_zero = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "Zero threshold", "threshold": 0.0},
        )
        assert r_zero.status_code == 200
        assert r_zero.json()["threshold_used"] == 0.0
        assert r_zero.json()["escalated"] is False
        assert r_zero.json()["escalation_reason"] is None

        r_one = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "Threshold one", "threshold": 1.0},
        )
        assert r_one.status_code == 200
        assert r_one.json()["threshold_used"] == 1.0
        assert r_one.json()["escalated"] is True
        assert r_one.json()["escalation_reason"] is not None

        stub.output = ProviderDecisionOutput(
            decision="APPROVE", confidence=0.75, reasoning="Exact boundary equality."
        )
        r_eq = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "Exact equality", "threshold": 0.75},
        )
        assert r_eq.status_code == 200
        assert r_eq.json()["escalated"] is False


def test_escalator_unit_boundaries():
    assert resolve_threshold(0.0, 0.75) == 0.0
    assert resolve_threshold(None, 0.75) == 0.75
    assert should_escalate(0.0, 0.0) is False
    assert should_escalate(0.9999, 1.0) is True
    assert should_escalate(1.0, 1.0) is False
    assert should_escalate(0.75, 0.75) is False
    assert "critically" in escalation_reason(0.3, 0.75).lower()
    assert "flagged" in escalation_reason(0.55, 0.75).lower()
    assert "marginally" in escalation_reason(0.70, 0.75).lower()
    with pytest.raises(ValueError):
        escalation_reason(0.75, 0.75)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"prompt": ""},
        {"prompt": "   "},
        {"prompt": 123},
        {"prompt": "ok", "threshold": -0.01},
        {"prompt": "ok", "threshold": 1.01},
        {"prompt": "ok", "threshold": True},
        {"prompt": "ok", "threshold": "0.5"},
        {"prompt": "ok", "context": ["not", "an", "object"]},
        {"prompt": "ok", "unexpected": "field"},
    ],
)
async def test_request_validation_rejects_invalid_inputs(make_app, payload: dict[str, Any]):
    app = make_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r = await client.post("/api/decide", headers=AUTH_HEADERS, json=payload)
        assert r.status_code == 400
        hist = (await client.get("/api/audit/history/all", headers=AUTH_HEADERS)).json()
        assert hist["total"] == 0


@pytest.mark.asyncio
async def test_request_size_and_strict_json_limits(make_app):
    app = make_app(max_request_bytes=256, max_prompt_chars=40, max_context_bytes=64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_big = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "x" * 300},
        )
        assert r_big.status_code == 413

        r_prompt_big = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "x" * 50},
        )
        assert r_prompt_big.status_code == 413

        r_ctx_big = await client.post(
            "/api/decide",
            headers=AUTH_HEADERS,
            json={"prompt": "ok", "context": {"k": "v" * 70}},
        )
        assert r_ctx_big.status_code == 413

        r_nan = await client.post(
            "/api/decide",
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
            content=b'{"prompt":"ok","threshold":NaN}',
        )
        assert r_nan.status_code == 400


@pytest.mark.asyncio
async def test_provider_failures_do_not_persist_or_leak_secrets(make_app):
    for err in (
        ProviderUnavailableError(),
        InvalidProviderResponseError("Decision provider output failed schema validation."),
    ):
        app = make_app(provider=StubProvider(error=err))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post("/api/decide", headers=AUTH_HEADERS, json={"prompt": "test"})
            assert r.status_code == 502
            assert TEST_API_KEY not in r.text
            hist = (await client.get("/api/audit/history/all", headers=AUTH_HEADERS)).json()
            assert hist["total"] == 0


@pytest.mark.parametrize(
    "raw_body",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"choices":[]}',
        b'{"choices":["bad"]}',
        b'{"choices":[{"message":{}}]}',
        b'{"choices":[{"message":{"content":""}}]}',
        b'{"choices":[{"message":{"content":"not json"}}]}',
        b'{"choices":[{"message":{"content":"[]"}}]}',
        b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\"}"}}]}',
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":1.5,\\"reasoning\\":\\"bad\\"}"}}]}'
        ),
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":-0.1,\\"reasoning\\":\\"bad\\"}"}}]}'
        ),
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":true,\\"reasoning\\":\\"bad\\"}"}}]}'
        ),
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":NaN,\\"reasoning\\":\\"bad\\"}"}}]}'
        ),
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":0.9,\\"reasoning\\":\\"   \\"}"}}]}'
        ),
        (
            b'{"choices":[{"message":{"content":"{\\"decision\\":\\"APPROVE\\",'
            b'\\"confidence\\":0.9,\\"reasoning\\":\\"ok\\",\\"extra\\":1}"}}]}'
        ),
    ],
)
def test_validate_openrouter_envelope_rejects_malformed(raw_body: bytes):
    with pytest.raises(InvalidProviderResponseError):
        validate_openrouter_envelope(raw_body, max_bytes=4096)


def test_validate_openrouter_envelope_rejects_oversized():
    body = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"decision": "APPROVE", "confidence": 0.9, "reasoning": "x" * 200}
                        )
                    }
                }
            ]
        }
    ).encode("utf-8")
    with pytest.raises(InvalidProviderResponseError):
        validate_openrouter_envelope(body, max_bytes=100)


@pytest.mark.asyncio
async def test_openrouter_provider_requires_key():
    provider = OpenRouterProvider(
        api_key="",
        model="openai/gpt-4o-mini",
        base_url="https://openrouter.ai/api/v1",
        timeout_seconds=5.0,
        max_response_bytes=4096,
    )
    with pytest.raises(Exception) as exc_info:
        await provider.decide("prompt", None)
    assert "not configured" in str(exc_info.value).lower()


def test_audit_id_validation_and_not_found(make_app):
    import asyncio

    async def _run() -> None:
        app = make_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_missing = await client.get("/api/audit/aud_doesnotexist", headers=AUTH_HEADERS)
            assert r_missing.status_code == 404
            r_bad = await client.get("/api/audit/bad!id", headers=AUTH_HEADERS)
            assert r_bad.status_code == 400

    asyncio.run(_run())


def test_production_settings_validation():
    with pytest.raises(ValueError):
        Settings(app_env="production", api_key="short", provider_mode="openrouter").validate()
    with pytest.raises(ValueError):
        Settings(
            app_env="production",
            api_key="a" * 24,
            provider_mode="deterministic",
        ).validate()
    with pytest.raises(ValueError):
        Settings(cors_allowed_origins=["*"]).validate()
    with pytest.raises(ValueError):
        Settings(database_url="postgresql://user:pass@localhost/db").validate()


def test_redacted_logging():
    assert REDACTED in redact_text("Authorization: Bearer super-secret-token")
    assert REDACTED in redact_text("key sk-1234567890abcdef")
    sanitized = redact_mapping(
        {"api_key": "abc", "prompt": "private text", "status_code": 502}
    )
    assert sanitized["api_key"] == REDACTED
    assert sanitized["prompt"] == REDACTED
    assert sanitized["status_code"] == 502

    formatter = RedactingJsonFormatter()
    record = logging.LogRecord(
        name="audit_engine.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="failed with Bearer secret123",
        args=(),
        exc_info=None,
    )
    record.fields = {"authorization": "Bearer secret123", "ok": True}
    rendered = json.loads(formatter.format(record))
    assert "secret123" not in json.dumps(rendered)
    assert rendered["fields"]["authorization"] == REDACTED
    assert rendered["fields"]["ok"] is True
