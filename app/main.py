from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import re
from typing import Any, AsyncIterator, Optional

from pydantic import ValidationError
from sqlalchemy import Engine
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings, settings as default_settings
from app.core.errors import (
    AuditEngineError,
    BadRequestError,
    NotFoundError,
    RequestTooLargeError,
)
from app.core.logging import configure_logging, get_logger
from app.core.security import verify_api_key
from app.db.integrity import canonical_json
from app.db.repository import (
    AuditRecordView,
    append_decision,
    export_checkpoint,
    get_record_by_id,
    list_records,
    verify_chain,
)
from app.db.session import check_schema_ready, create_sqlite_engine, run_migrations
from app.engine.decider import DecisionProvider, build_provider
from app.engine.escalator import escalation_reason, resolve_threshold, should_escalate
from app.engine.schemas import parse_strict_json
from app.schemas import (
    AuditRecordResponse,
    ChainVerificationResponse,
    CheckpointResponse,
    DecisionRequest,
    DecisionResponse,
    PaginatedAuditResponse,
)

SERVICE_VERSION = "2.0.0"
MAX_PAGE_LIMIT = 200
DEFAULT_PAGE_LIMIT = 50
_AUDIT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

logger = get_logger("api")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(
                    [
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"cache-control", b"no-store"),
                        (b"referrer-policy", b"no-referrer"),
                    ]
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _error_response(exc: AuditEngineError) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.error_code, "detail": exc.public_detail},
        headers=headers,
    )


def _record_to_response(view: AuditRecordView) -> dict[str, Any]:
    return AuditRecordResponse(
        id=view.id,
        seq=view.seq,
        schema_version=view.schema_version,
        prompt=view.prompt,
        prompt_sha256=view.prompt_sha256,
        prompt_length=view.prompt_length,
        context=view.context,
        context_sha256=view.context_sha256,
        decision=view.decision,
        confidence=view.confidence,
        reasoning=view.reasoning,
        escalated=view.escalated,
        escalation_reason=view.escalation_reason,
        threshold_used=view.threshold_used,
        model_used=view.model_used,
        prev_hash=view.prev_hash,
        entry_hash=view.entry_hash,
        created_at=view.created_at,
    ).dict()


def _parse_pagination(request: Request) -> tuple[int, int]:
    raw_limit = request.query_params.get("limit", str(DEFAULT_PAGE_LIMIT))
    raw_offset = request.query_params.get("offset", "0")
    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except ValueError as exc:
        raise BadRequestError("limit and offset must be integers.") from exc
    if not (1 <= limit <= MAX_PAGE_LIMIT):
        raise BadRequestError(f"limit must be between 1 and {MAX_PAGE_LIMIT}.")
    if offset < 0:
        raise BadRequestError("offset must be >= 0.")
    return limit, offset


async def _read_bounded_json(request: Request, max_bytes: int) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise BadRequestError("Invalid Content-Length header.") from exc
        if declared > max_bytes:
            raise RequestTooLargeError()

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise RequestTooLargeError()
        chunks.append(chunk)

    raw_body = b"".join(chunks)
    if not raw_body:
        raise BadRequestError("Request body must not be empty.")
    try:
        parsed = parse_strict_json(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise BadRequestError("Request body must be valid strict JSON.") from exc
    if not isinstance(parsed, dict):
        raise BadRequestError("Request body must be a JSON object.")
    return parsed


def _build_openapi_schema() -> dict[str, Any]:
    schemas = {
        "DecisionRequest": DecisionRequest.schema(),
        "DecisionResponse": DecisionResponse.schema(),
        "AuditRecordResponse": AuditRecordResponse.schema(),
        "PaginatedAuditResponse": PaginatedAuditResponse.schema(),
        "ChainVerificationResponse": ChainVerificationResponse.schema(),
        "CheckpointResponse": CheckpointResponse.schema(),
    }
    auth_req: list[dict[str, list[str]]] = [{"ApiKeyHeader": []}, {"BearerAuth": []}]
    pagination_params = [
        {
            "name": "limit",
            "in": "query",
            "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
        },
        {
            "name": "offset",
            "in": "query",
            "schema": {"type": "integer", "minimum": 0, "default": 0},
        },
    ]
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Decision Audit Engine",
            "version": SERVICE_VERSION,
            "description": (
                "Tamper-evident decision recording with canonical SHA-256 hash chaining, "
                "serialized SQLite appends, configurable escalation, checkpoint verification, "
                "and API-key authentication. Confidence is an uncalibrated model-supplied score; "
                "reasoning is a model-provided rationale."
            ),
        },
        "components": {
            "securitySchemes": {
                "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": schemas,
        },
        "paths": {
            "/health": {
                "get": {
                    "summary": "Liveness check",
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/decide": {
                "post": {
                    "summary": "Record a validated decision",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DecisionRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Decision recorded"}},
                }
            },
            "/api/audit/history/all": {
                "get": {
                    "summary": "Paginated audit history",
                    "security": auth_req,
                    "parameters": pagination_params,
                    "responses": {"200": {"description": "Paginated audit records"}},
                }
            },
            "/api/audit/escalations/all": {
                "get": {
                    "summary": "Paginated escalated audit records",
                    "security": auth_req,
                    "parameters": pagination_params,
                    "responses": {"200": {"description": "Paginated escalated records"}},
                }
            },
            "/api/audit/verify": {
                "get": {
                    "summary": "Verify hash chain integrity and optional external checkpoint",
                    "security": auth_req,
                    "parameters": [
                        {
                            "name": "expected_head_seq",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 0},
                        },
                        {
                            "name": "expected_head_hash",
                            "in": "query",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "mode",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["exact", "prefix"],
                                "default": "exact",
                            },
                        },
                    ],
                    "responses": {"200": {"description": "Verification report"}},
                }
            },
            "/api/audit/checkpoint": {
                "get": {
                    "summary": "Export current head checkpoint",
                    "security": auth_req,
                    "responses": {"200": {"description": "Checkpoint JSON"}},
                }
            },
            "/api/audit/{audit_id}": {
                "get": {
                    "summary": "Retrieve a single audit record",
                    "security": auth_req,
                    "parameters": [
                        {
                            "name": "audit_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {"description": "Audit record"},
                        "404": {"description": "Not found"},
                    },
                }
            },
        },
    }


def create_app(
    cfg: Optional[Settings] = None,
    *,
    engine: Optional[Engine] = None,
    provider: Optional[DecisionProvider] = None,
) -> Starlette:
    active_cfg = cfg if cfg is not None else default_settings
    active_cfg.validate()
    configure_logging(active_cfg.log_level)

    owns_engine = engine is None
    active_engine = engine if engine is not None else create_sqlite_engine(active_cfg.database_url)
    active_provider = provider if provider is not None else build_provider(active_cfg)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        if active_cfg.auto_migrate:
            await run_in_threadpool(run_migrations, active_cfg.database_url, "head")
        yield
        if owns_engine:
            active_engine.dispose()

    async def handle_audit_error(_request: Request, exc: Exception) -> Response:
        assert isinstance(exc, AuditEngineError)
        return _error_response(exc)

    async def handle_unexpected_error(_request: Request, exc: Exception) -> Response:
        logger.error("unhandled_error", extra={"fields": {"error_type": type(exc).__name__}})
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "detail": "An internal error occurred."},
        )

    async def root(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "service": "Decision Audit Engine",
                "version": SERVICE_VERSION,
                "status": "ok",
                "openapi": "/openapi.json",
            }
        )

    async def health(_request: Request) -> JSONResponse:
        ready = await run_in_threadpool(check_schema_ready, active_engine)
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ok" if ready else "schema_not_ready"},
        )

    async def openapi_json(_request: Request) -> JSONResponse:
        return JSONResponse(_build_openapi_schema())

    async def decide(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        raw_payload = await _read_bounded_json(request, active_cfg.max_request_bytes)

        try:
            req = DecisionRequest(**raw_payload)
        except ValidationError as exc:
            raise BadRequestError("Invalid decision request payload.") from exc

        if len(req.prompt) > active_cfg.max_prompt_chars:
            raise RequestTooLargeError(
                f"prompt exceeds maximum length of {active_cfg.max_prompt_chars} characters."
            )
        if req.context is not None:
            ctx_bytes = len(canonical_json(req.context).encode("utf-8"))
            if ctx_bytes > active_cfg.max_context_bytes:
                raise RequestTooLargeError(
                    "context exceeds maximum serialized size of "
                    f"{active_cfg.max_context_bytes} bytes."
                )

        threshold = resolve_threshold(req.threshold, active_cfg.escalation_threshold)
        provider_result = await active_provider.decide(req.prompt, req.context)
        output = provider_result.output

        escalated = should_escalate(output.confidence, threshold)
        reason = escalation_reason(output.confidence, threshold) if escalated else None

        record = await run_in_threadpool(
            append_decision,
            active_engine,
            prompt=req.prompt,
            context=req.context,
            decision=output.decision,
            confidence=output.confidence,
            reasoning=output.reasoning,
            escalated=escalated,
            escalation_reason=reason,
            threshold_used=threshold,
            model_used=provider_result.model_used,
            store_raw_prompt=active_cfg.store_raw_prompt,
            store_raw_context=active_cfg.store_raw_context,
        )

        response = DecisionResponse(
            decision=record.decision,
            confidence=record.confidence,
            reasoning=record.reasoning,
            escalated=record.escalated,
            escalation_reason=record.escalation_reason,
            threshold_used=threshold,
            audit_id=record.id,
            seq=record.seq,
            prompt_sha256=record.prompt_sha256,
            context_sha256=record.context_sha256,
            prev_hash=record.prev_hash,
            entry_hash=record.entry_hash,
            model_used=record.model_used,
            timestamp=record.created_at,
        )
        return JSONResponse(response.dict())

    async def get_history(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        limit, offset = _parse_pagination(request)
        items, total = await run_in_threadpool(
            list_records,
            active_engine,
            limit=limit,
            offset=offset,
            escalated_only=False,
        )
        has_more = offset + len(items) < total
        payload = PaginatedAuditResponse(
            items=[AuditRecordResponse(**_record_to_response(item)) for item in items],
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
            next_offset=(offset + len(items)) if has_more else None,
        )
        return JSONResponse(payload.dict())

    async def get_escalations(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        limit, offset = _parse_pagination(request)
        items, total = await run_in_threadpool(
            list_records,
            active_engine,
            limit=limit,
            offset=offset,
            escalated_only=True,
        )
        has_more = offset + len(items) < total
        payload = PaginatedAuditResponse(
            items=[AuditRecordResponse(**_record_to_response(item)) for item in items],
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
            next_offset=(offset + len(items)) if has_more else None,
        )
        return JSONResponse(payload.dict())

    async def verify_audit(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        raw_seq = request.query_params.get("expected_head_seq")
        raw_hash = request.query_params.get("expected_head_hash")
        mode = request.query_params.get("mode", "exact").strip().lower()

        expected_seq: Optional[int] = None
        if raw_seq is not None:
            try:
                expected_seq = int(raw_seq)
            except ValueError as exc:
                raise BadRequestError("expected_head_seq must be an integer.") from exc

        try:
            result = await run_in_threadpool(
                verify_chain,
                active_engine,
                expected_head_seq=expected_seq,
                expected_head_hash=raw_hash,
                mode=mode,
            )
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc

        return JSONResponse(asdict(result))

    async def checkpoint(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        cp = await run_in_threadpool(export_checkpoint, active_engine)
        return JSONResponse(asdict(cp))

    async def get_audit(request: Request) -> JSONResponse:
        verify_api_key(request, active_cfg.api_key)
        audit_id = request.path_params["audit_id"]
        if not _AUDIT_ID_RE.match(audit_id):
            raise BadRequestError("Invalid audit_id format.")
        record = await run_in_threadpool(get_record_by_id, active_engine, audit_id)
        if record is None:
            raise NotFoundError()
        return JSONResponse(_record_to_response(record))

    # Static /api/audit/* routes are declared before /api/audit/{audit_id}.
    routes = [
        Route("/", root, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route("/openapi.json", openapi_json, methods=["GET"]),
        Route("/api/decide", decide, methods=["POST"]),
        Route("/api/audit/history/all", get_history, methods=["GET"]),
        Route("/api/audit/escalations/all", get_escalations, methods=["GET"]),
        Route("/api/audit/verify", verify_audit, methods=["GET"]),
        Route("/api/audit/checkpoint", checkpoint, methods=["GET"]),
        Route("/api/audit/{audit_id}", get_audit, methods=["GET"]),
    ]

    middleware: list[Middleware] = [Middleware(SecurityHeadersMiddleware)]
    if active_cfg.cors_allowed_origins:
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=active_cfg.cors_allowed_origins,
                allow_methods=["GET", "POST"],
                allow_headers=["Authorization", "X-API-Key", "Content-Type"],
            )
        )

    app = Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
        exception_handlers={
            AuditEngineError: handle_audit_error,
            Exception: handle_unexpected_error,
        },
    )
    app.state.settings = active_cfg
    app.state.engine = active_engine
    return app


app = create_app()
