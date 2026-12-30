import hmac
from typing import Optional

from starlette.requests import Request

from app.core.errors import AuthenticationNotConfiguredError, UnauthorizedError


def _extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if auth_header is None:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise UnauthorizedError()
    token = parts[1].strip()
    if not token:
        raise UnauthorizedError()
    return token


def verify_api_key(request: Request, configured_api_key: str) -> None:
    """Enforce single-boundary API key authentication with constant-time comparison."""
    expected = configured_api_key.strip()
    if not expected:
        raise AuthenticationNotConfiguredError()

    x_api_key_raw = request.headers.get("x-api-key")
    auth_raw = request.headers.get("authorization")

    x_api_key = x_api_key_raw.strip() if x_api_key_raw is not None else None
    bearer_token = _extract_bearer_token(auth_raw) if auth_raw is not None else None

    if x_api_key is not None and not x_api_key:
        raise UnauthorizedError()

    if x_api_key is not None and bearer_token is not None:
        if not hmac.compare_digest(x_api_key, bearer_token):
            raise UnauthorizedError()
        presented = x_api_key
    elif x_api_key is not None:
        presented = x_api_key
    elif bearer_token is not None:
        presented = bearer_token
    else:
        raise UnauthorizedError()

    if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        raise UnauthorizedError()
