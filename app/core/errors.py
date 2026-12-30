from typing import Optional


class AuditEngineError(Exception):
    """Base error with a stable public code, HTTP status, and redacted message."""

    status_code: int = 500
    error_code: str = "internal_error"
    public_detail: str = "An internal error occurred."

    def __init__(
        self,
        public_detail: Optional[str] = None,
        *,
        error_code: Optional[str] = None,
        status_code: Optional[int] = None,
    ) -> None:
        if public_detail is not None:
            self.public_detail = public_detail
        if error_code is not None:
            self.error_code = error_code
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.public_detail)


class AuthenticationNotConfiguredError(AuditEngineError):
    status_code = 503
    error_code = "authentication_not_configured"
    public_detail = "Service authentication is not configured."


class UnauthorizedError(AuditEngineError):
    status_code = 401
    error_code = "unauthorized"
    public_detail = "Invalid or missing API credentials."


class RequestTooLargeError(AuditEngineError):
    status_code = 413
    error_code = "request_too_large"
    public_detail = "Request body exceeds the configured maximum size."


class BadRequestError(AuditEngineError):
    status_code = 400
    error_code = "bad_request"
    public_detail = "Invalid request."


class NotFoundError(AuditEngineError):
    status_code = 404
    error_code = "not_found"
    public_detail = "Audit record not found."


class ProviderNotConfiguredError(AuditEngineError):
    status_code = 503
    error_code = "provider_not_configured"
    public_detail = "Decision provider is not configured."


class ProviderUnavailableError(AuditEngineError):
    status_code = 502
    error_code = "provider_unavailable"
    public_detail = "Decision provider request failed."


class InvalidProviderResponseError(AuditEngineError):
    status_code = 502
    error_code = "invalid_provider_response"
    public_detail = "Decision provider returned a malformed or invalid response."


class PersistenceError(AuditEngineError):
    status_code = 503
    error_code = "persistence_error"
    public_detail = "Failed to persist audit record."


class ChainStateInconsistentError(AuditEngineError):
    status_code = 409
    error_code = "chain_state_inconsistent"
    public_detail = "Audit chain state is inconsistent with persisted records."
