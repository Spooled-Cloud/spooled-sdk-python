"""
Custom exception classes for Spooled SDK.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

# The API sends ``details`` as an object for most errors but as a list of
# ``{field, message, code}`` entries for validation failures.
ErrorDetails = dict[str, Any] | list[Any] | None


class SpooledError(Exception):
    """Base error class for all Spooled SDK errors."""

    # Whether the API itself gave the answer; None when nobody has looked.
    _from_api: bool | None = None

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: str = "unknown_error",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details
        self.request_id = request_id

    def is_retryable(self) -> bool:
        """Check if this error is retryable.

        Among the plain 4xx codes that is 408 (the server never saw a complete
        request) and a 404 that does not come from the API: a proxy has no route
        while the API restarts. Subclasses widen this for 429, 5xx, network errors.
        """
        return self.status_code == 408 or (self.status_code == 404 and is_foreign_answer(self))

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.code}: {self.message})"


class AuthenticationError(SpooledError):
    """401 - Authentication failed."""

    def __init__(
        self,
        message: str = "Authentication failed",
        *,
        code: str = "authentication_error",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=401,
            code=code,
            details=details,
            request_id=request_id,
        )


class AuthorizationError(SpooledError):
    """403 - Access denied."""

    def __init__(
        self,
        message: str = "Access denied",
        *,
        code: str = "authorization_error",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=403,
            code=code,
            details=details,
            request_id=request_id,
        )


class NotFoundError(SpooledError):
    """404 - Resource not found."""

    def __init__(
        self,
        message: str = "Resource not found",
        *,
        code: str = "not_found",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=404,
            code=code,
            details=details,
            request_id=request_id,
        )


class ConflictError(SpooledError):
    """409 - Conflict (e.g., duplicate resource)."""

    def __init__(
        self,
        message: str = "Resource conflict",
        *,
        code: str = "conflict",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=409,
            code=code,
            details=details,
            request_id=request_id,
        )


def is_foreign_answer(error: BaseException) -> bool:
    """Whether something between the client and the API gave the answer.

    A proxy answers while the API restarts, a firewall or a login page in place of
    it. That is an outage: it says nothing about a job, a stream or an id.
    """
    if not isinstance(error, SpooledError) or error.status_code <= 0:
        return False
    if error._from_api is None:
        return error.code in ("unknown_error", "INVALID_RESPONSE", "REDIRECT")
    return not error._from_api


def is_api_answer(body: Any, headers: Mapping[str, str] | None) -> bool:
    """Whether an answer comes from the API: it names the API's version, or it is an
    error with a text ``code`` and a text ``message``."""
    return _header_get(headers, "X-Api-Version") is not None or (
        isinstance(body, dict)
        and isinstance(body.get("code"), str)
        and isinstance(body.get("message"), str)
    )


def is_lease_expired(error: BaseException) -> bool:
    """True for HTTP 409 ``LEASE_EXPIRED``.

    The API uses that one code both when the lease timed out and when
    ``lease_id`` does not match the job's current lease. Either way this
    worker no longer holds the job, so it must not complete or fail it.
    """
    return isinstance(error, ConflictError) and error.code.upper() == "LEASE_EXPIRED"


class ValidationError(SpooledError):
    """400/422 - Validation failed.

    The API answers 400 for field-rule failures (length, range) and 422 for a
    body it could not deserialize (missing or mistyped field); both are the
    caller's invalid input, so both raise this class. ``status_code`` tells
    them apart.
    """

    def __init__(
        self,
        message: str = "Validation failed",
        *,
        code: str = "validation_error",
        details: ErrorDetails = None,
        request_id: str | None = None,
        status_code: int = 400,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=details,
            request_id=request_id,
        )


class PayloadTooLargeError(SpooledError):
    """413 - Request payload too large."""

    def __init__(
        self,
        message: str = "Request payload too large",
        *,
        code: str = "payload_too_large",
        details: ErrorDetails = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=413,
            code=code,
            details=details,
            request_id=request_id,
        )


class RateLimitError(SpooledError):
    """429 - Rate limit exceeded.

    ``limit``, ``remaining`` and ``reset`` come from the ``X-RateLimit-Limit``,
    ``X-RateLimit-Remaining`` and ``X-RateLimit-Reset`` headers (``reset`` is
    the Unix-seconds value as an aware UTC ``datetime``), ``scope`` from
    ``X-RateLimit-Scope`` and ``retry_after`` from ``Retry-After``. The API
    sends the ``X-RateLimit-*`` headers on every response; the latest values
    are also on ``client.rate_limit``.
    """

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        *,
        code: str = "rate_limit_exceeded",
        details: ErrorDetails = None,
        request_id: str | None = None,
        retry_after: int = 60,
        limit: int | None = None,
        remaining: int | None = None,
        reset: datetime | None = None,
        scope: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=429,
            code=code,
            details=details,
            request_id=request_id,
        )
        self.retry_after = retry_after
        # False while ``retry_after`` is only the default, not the server's word.
        self.retry_after_sent = False
        self.limit = limit
        self.remaining = remaining
        self.reset = reset
        self.scope = scope

    def is_retryable(self) -> bool:
        return True

    def get_retry_after(self) -> int:
        """Get the number of seconds to wait before retrying."""
        return self.retry_after


class QuotaExceededError(RateLimitError):
    """429 ``QUOTA_EXCEEDED`` - a plan limit was hit (daily job cap, active jobs, queues...).

    Unlike a rate limit this does not clear in seconds, so it is never retried,
    does not count toward the circuit breaker (it must not block worker acks or
    reads), and carries no ``retry_after``. It subclasses :class:`RateLimitError`
    so existing ``except RateLimitError`` handlers keep catching it.
    """

    def __init__(
        self,
        message: str = "Plan limit exceeded",
        *,
        code: str = "QUOTA_EXCEEDED",
        details: ErrorDetails = None,
        request_id: str | None = None,
        resource: str | None = None,
        current: int | None = None,
        limit: int | None = None,
        plan: str | None = None,
        upgrade_to: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            details=details,
            request_id=request_id,
            retry_after=0,
            limit=limit,
        )
        self.resource = resource
        self.current = current
        self.plan = plan
        self.upgrade_to = upgrade_to

    def is_retryable(self) -> bool:
        return False


class ServerError(SpooledError):
    """5xx - Server error.

    ``retry_after`` is the server's ``Retry-After`` in seconds, when it sent one.
    """

    def __init__(
        self,
        message: str = "Server error",
        *,
        status_code: int = 500,
        code: str = "server_error",
        details: ErrorDetails = None,
        request_id: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=details,
            request_id=request_id,
        )
        self.retry_after = retry_after

    def is_retryable(self) -> bool:
        return True


class NetworkError(SpooledError):
    """Network request failed (no response)."""

    def __init__(
        self,
        message: str = "Network request failed",
        *,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message, status_code=0, code="network_error")
        self.__cause__ = cause

    def is_retryable(self) -> bool:
        return True


class TimeoutError(SpooledError):
    """Request timed out."""

    def __init__(
        self,
        message: str = "Request timed out",
        timeout_seconds: float = 0,
    ) -> None:
        super().__init__(message, status_code=0, code="timeout")
        self.timeout_seconds = timeout_seconds

    def is_retryable(self) -> bool:
        return True


class CircuitBreakerOpenError(SpooledError):
    """Circuit breaker is open."""

    def __init__(
        self,
        message: str = "Circuit breaker is open",
    ) -> None:
        super().__init__(message, status_code=0, code="circuit_breaker_open")

    def is_retryable(self) -> bool:
        return False


class UnsupportedOperationError(SpooledError):
    """The SDK method exists but the Spooled API has no such operation.

    Raised before any network call, so code that still calls a removed or
    never-implemented route fails loudly with an explanation instead of a
    confusing 404/400 from the server.
    """

    def __init__(
        self,
        message: str = "This operation is not supported by the Spooled API",
    ) -> None:
        super().__init__(message, status_code=0, code="unsupported_operation")


class JobAbortedError(Exception):
    """Raised when a job is aborted during processing."""

    def __init__(self, message: str = "Job was aborted") -> None:
        super().__init__(message)
        self.message = message


def is_spooled_error(error: Exception) -> bool:
    """Check if an exception is a Spooled SDK error."""
    return isinstance(error, SpooledError)


def _header_get(headers: Mapping[str, str] | None, name: str) -> str | None:
    """Case-insensitively read a header value from any mapping."""
    if not headers:
        return None
    # httpx.Headers is already case-insensitive; fall back to a manual scan
    # for plain dicts.
    try:
        value = headers.get(name)  # type: ignore[call-arg]
    except TypeError:
        value = None
    if value is not None:
        return value
    lowered = name.lower()
    for key, val in headers.items():
        if key.lower() == lowered:
            return val
    return None


def _parse_retry_after(value: str | None) -> int | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    # Numeric form: delta-seconds.
    try:
        return max(0, math.ceil(float(value)))
    except OverflowError:  # "inf"
        return None
    except ValueError:
        pass
    # HTTP-date form.
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if retry_at is None:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    delta = (retry_at - datetime.now(timezone.utc)).total_seconds()
    return max(0, math.ceil(delta))


def _parse_int_header(value: str | None) -> int | None:
    """Parse an integer header value, returning None if absent/invalid."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_quota_response(code: str, body: Any, retry_after_header: str | None) -> bool:
    """Whether a 429 is a plan limit (``QUOTA_EXCEEDED``) rather than a rate limit.

    The backend tags plan-limit rejections with ``code: QUOTA_EXCEEDED`` and an
    ``error: limit_exceeded`` body, and sends no ``Retry-After``. A 429 that
    carries such a body without a ``Retry-After`` hint is treated the same, so
    an older or proxied response is not retried with long sleeps.
    """
    if str(code).upper() == "QUOTA_EXCEEDED":
        return True
    if retry_after_header is not None or not isinstance(body, dict):
        return False
    return body.get("error") == "limit_exceeded" or all(
        key in body for key in ("resource", "limit", "plan")
    )


def create_error_from_response(
    status_code: int,
    body: Any = None,
    request_id: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> SpooledError:
    """Create appropriate error from HTTP response."""
    error = _typed_error(status_code, body, request_id, headers)
    error._from_api = is_api_answer(body, headers)
    return error


def _typed_error(
    status_code: int,
    body: Any,
    request_id: str | None,
    headers: Mapping[str, str] | None,
) -> SpooledError:
    if isinstance(body, dict):
        # Always text from the API. Others may send a number.
        code = body.get("code")
        code = code if isinstance(code, str) and code else "unknown_error"
        message = body.get("message")
        message = message if isinstance(message, str) else "Unknown error"
        details = body.get("details")
    elif isinstance(body, str) and body:
        # Proxies sometimes JSON-encode a bare string as the error body.
        code = "unknown_error"
        message = body
        details = None
    else:
        code = "unknown_error"
        message = "Unknown error"
        details = None

    if status_code == 422:
        return ValidationError(
            message,
            code=code,
            details=details,
            request_id=request_id,
            status_code=422,
        )

    if status_code == 429 and _is_quota_response(code, body, _header_get(headers, "Retry-After")):
        quota = body if isinstance(body, dict) else {}
        return QuotaExceededError(
            message,
            code="QUOTA_EXCEEDED",
            details=details,
            request_id=request_id,
            resource=quota.get("resource"),
            current=quota.get("current"),
            limit=quota.get("limit"),
            plan=quota.get("plan"),
            upgrade_to=quota.get("upgrade_to"),
        )

    error_classes: dict[int, type[SpooledError]] = {
        400: ValidationError,
        401: AuthenticationError,
        403: AuthorizationError,
        404: NotFoundError,
        409: ConflictError,
        413: PayloadTooLargeError,
        429: RateLimitError,
    }

    if status_code in error_classes:
        error_class = error_classes[status_code]
        if error_class == RateLimitError:
            # Honor the server's rate-limit signalling instead of the default
            # backoff so retries wait as long as the server asked.
            rate_kwargs: dict[str, Any] = {}
            retry_after = _parse_retry_after(_header_get(headers, "Retry-After"))
            if retry_after is not None:
                rate_kwargs["retry_after"] = retry_after
            limit = _parse_int_header(_header_get(headers, "X-RateLimit-Limit"))
            if limit is not None:
                rate_kwargs["limit"] = limit
            remaining = _parse_int_header(_header_get(headers, "X-RateLimit-Remaining"))
            if remaining is not None:
                rate_kwargs["remaining"] = remaining
            reset_epoch = _parse_int_header(_header_get(headers, "X-RateLimit-Reset"))
            if reset_epoch is not None:
                with contextlib.suppress(OverflowError, OSError, ValueError):
                    rate_kwargs["reset"] = datetime.fromtimestamp(reset_epoch, tz=timezone.utc)
            scope = _header_get(headers, "X-RateLimit-Scope")
            if scope:
                rate_kwargs["scope"] = scope.strip()
            error = RateLimitError(
                message,
                code=code,
                details=details,
                request_id=request_id,
                **rate_kwargs,
            )
            error.retry_after_sent = retry_after is not None
            return error
        return error_class(
            message,
            code=code,
            details=details,
            request_id=request_id,
        )

    if 500 <= status_code < 600:
        return ServerError(
            message,
            status_code=status_code,
            code=code,
            details=details,
            request_id=request_id,
            retry_after=_parse_retry_after(_header_get(headers, "Retry-After")),
        )

    return SpooledError(
        message,
        status_code=status_code,
        code=code,
        details=details,
        request_id=request_id,
    )
