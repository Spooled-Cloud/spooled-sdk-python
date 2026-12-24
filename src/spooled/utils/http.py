"""
Synchronous HTTP client using httpx.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import Any, TypeVar
from urllib.parse import urlencode, urlsplit

import httpx

from spooled.config import API_BASE_PATH, ResolvedConfig
from spooled.errors import (
    NetworkError,
    SpooledError,
    TimeoutError,
    create_error_from_response,
    is_api_answer,
)
from spooled.types.common import RateLimitInfo
from spooled.utils.acks import AckOperation, is_no_verdict, is_recorded, may_have_arrived
from spooled.utils.casing import convert_query_params, convert_request, convert_response
from spooled.utils.circuit_breaker import CircuitBreaker, is_outage
from spooled.utils.retry import with_retry

T = TypeVar("T")

# HTTP methods that are safe to retry automatically because replaying them has
# no additional side effect. POST/PATCH are excluded unless the caller supplies
# an idempotency key (see ``_is_idempotent``).
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


# (timeout, skip_retry) for the requests of the current context.
_call_limits: ContextVar[tuple[float, bool] | None] = ContextVar("spooled_limits", default=None)


@contextlib.contextmanager
def call_limits(*, timeout: float, skip_retry: bool) -> Iterator[None]:
    """Limit the API calls made in this block, on either client.

    ``timeout`` never prolongs the one the client was configured with.
    A worker needs that for its acks and heartbeats. Parameters on the resource
    methods would break every subclass and test double without them.
    """
    token = _call_limits.set((timeout, skip_retry))
    try:
        yield
    finally:
        _call_limits.reset(token)


def _is_idempotent(
    method: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> bool:
    """Decide whether a request is safe to auto-retry.

    GET/PUT/DELETE/HEAD/OPTIONS are idempotent by definition. Non-idempotent
    methods (POST/PATCH) are only considered safe to replay when the request body
    carries an ``idempotency_key``, so the backend can de-duplicate a replayed
    write (e.g. avoid creating duplicate jobs). A blank key does not count, and
    neither does an ``Idempotency-Key`` header: the API ignores both.
    """
    if method.upper() in IDEMPOTENT_METHODS:
        return True

    key = body.get("idempotency_key") if isinstance(body, dict) else None
    return isinstance(key, str) and bool(key.strip())


def _error_for(response: httpx.Response) -> SpooledError:
    """The typed error for an answer that is not a success."""
    status = response.status_code
    if 300 <= status < 400:
        # Not followed: a redirect would carry the admin key and the webhook
        # token to another host, and turn a POST into a GET.
        target = urlsplit(response.headers.get("Location", ""))._replace(query="", fragment="")
        redirect = SpooledError(
            f"The server redirected the request to {target.geturl() or 'another address'}. "
            "Redirects are not followed; set base_url to the final address.",
            status_code=status,
            code="REDIRECT",
        )
        redirect._from_api = is_api_answer(None, response.headers)
        return redirect
    try:
        body: Any = response.json()
    except Exception:
        # Not from the API: say what it is instead of "Unknown error".
        text = response.text.strip()
        body = f"HTTP {status} {response.reason_phrase}".rstrip()
        if text and "html" not in response.headers.get("Content-Type", ""):
            body = f"{body}: {text[:200]}"
    if (
        isinstance(body, dict)
        and body
        and not body.keys() & {"code", "message", "details", "error"}
    ):
        # Not the API's error form, for example the report of /health.
        body = {"message": f"HTTP {status} {response.reason_phrase}".rstrip(), "details": body}
    return create_error_from_response(
        status, body, response.headers.get("X-Request-Id"), response.headers
    )


def _body_of(response: httpx.Response) -> Any:
    """The decoded body of a successful answer."""
    if response.status_code == 204:
        return None
    content_type = response.headers.get("Content-Type", "")
    if "application/json" in content_type:
        try:
            return response.json()
        except ValueError as e:
            raise SpooledError(
                "The server's answer is not valid JSON",
                status_code=response.status_code,
                code="INVALID_RESPONSE",
                request_id=response.headers.get("X-Request-Id"),
            ) from e
    is_page = "text/html" in content_type or (
        # The text of a proxy. The API answers in JSON, except for its metrics.
        content_type.startswith("text/")
        and response.request.url.path.startswith(f"{API_BASE_PATH}/")
    )
    if is_page and not is_api_answer(None, response.headers):
        # A login page or a parked domain. Taken for an answer, it would make a
        # heartbeat or a delete look successful.
        raise SpooledError(
            "The server answered with a web page instead of JSON. Is base_url right?",
            status_code=response.status_code,
            code="INVALID_RESPONSE",
        )
    # Non-JSON response (e.g., Prometheus metrics)
    return response.text


class _Call:
    """What the tries of one ``request()`` share."""

    def __init__(
        self,
        config: ResolvedConfig,
        breaker: CircuitBreaker | None,
        ack: AckOperation | None,
    ) -> None:
        limits = _call_limits.get()
        # None: whatever the client is configured with.
        self.timeout: float | None = None
        if limits is not None and limits[0] < config.timeout:
            self.timeout = limits[0]
        self.skip_retry = limits is not None and limits[1]
        self._breaker = breaker
        self._ack = ack
        self._answer_lost = False
        self._counted = False

    def begin(self) -> Any:
        """Before a try; raises ``CircuitBreakerOpenError`` when the breaker is open."""
        return None if self._breaker is None else self._breaker.begin()

    def end(self, attempt: Any, error: BaseException | None) -> None:
        """After a try. A failing call counts once, however often it was tried."""
        if self._breaker is None:
            return
        if error is not None and is_outage(error):
            if self._counted:
                self._breaker.release(attempt)
                return
            self._counted = True
        self._breaker.end(attempt, error)

    def is_recorded(self, error: Exception) -> bool:
        """Whether an ack that ends in ``error`` was carried out by an earlier try."""
        if self._ack is None:
            return False
        if self._answer_lost and is_recorded(self._ack, error, True):
            return True
        self._answer_lost = self._answer_lost or may_have_arrived(error)
        return False


class HttpClient:
    """
    Synchronous HTTP client.

    Handles all HTTP communication with the Spooled API including:
    - URL building and query string encoding
    - JSON request/response handling
    - Timeout support
    - Automatic retry with exponential backoff
    - Circuit breaker protection
    - Case conversion
    """

    def __init__(
        self,
        config: ResolvedConfig,
        circuit_breaker: CircuitBreaker,
    ) -> None:
        self.config = config
        self.circuit_breaker = circuit_breaker
        self._auth_token: str | None = config.access_token or config.api_key
        self._refresh_token_fn: Callable[[], str] | None = None
        # Serializes token refreshes so concurrent 401s trigger a single refresh:
        # the first thread refreshes while the others wait on the lock, then see
        # the new token and replay. ``_refresh_state.active`` is per thread and
        # only stops the refresh call's own request from recursing into another
        # refresh; it must not stop *other* threads from joining the wait.
        self._refresh_lock = threading.Lock()
        self._refresh_state = threading.local()
        # X-RateLimit-* of the most recent response that carried them (the API
        # sends them on every response). Shared by all threads using this client.
        self.rate_limit: RateLimitInfo | None = None

        # Create httpx client
        self._client = httpx.Client(
            timeout=httpx.Timeout(
                timeout=config.timeout,
                connect=config.connect_timeout,
            ),
            headers=self._build_default_headers(),
        )

    def _build_default_headers(self) -> dict[str, str]:
        """Build default headers for all requests."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent,
            **self.config.headers,
        }
        return headers

    def set_auth_token(self, token: str) -> None:
        """Set the authentication token."""
        self._auth_token = token

    def set_refresh_token_fn(self, fn: Callable[[], str]) -> None:
        """Set the token refresh function."""
        self._refresh_token_fn = fn

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        skip_api_prefix: bool = False,
    ) -> str:
        """Build full URL with query parameters."""
        # Ensure path starts with /api/v1 unless explicitly skipped
        if skip_api_prefix or path.startswith("/api/"):
            full_path = path
        else:
            full_path = f"{API_BASE_PATH}{path}"

        url = f"{self.config.base_url}{full_path}"

        if params:
            converted_params = convert_query_params(params)
            if converted_params:
                # urlencode percent-escapes reserved characters so values
                # containing '=', '&', '+', spaces, etc. survive intact.
                query_string = urlencode(converted_params)
                url = f"{url}?{query_string}"

        return url

    def _build_headers(self, custom_headers: dict[str, str] | None = None) -> dict[str, str]:
        """Build request headers."""
        headers: dict[str, str] = {}

        # Add auth token if available
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"

        # Add custom headers
        if custom_headers:
            headers.update(custom_headers)

        return headers

    def _try_refresh_token(self, token_before: str | None) -> bool:
        """Refresh the auth token once, guarding against concurrent refreshes.

        Returns True if a usable (possibly already-refreshed) token is
        available afterwards, False if refresh failed.
        """
        if self._refresh_token_fn is None:
            return False
        with self._refresh_lock:
            # Another thread may have refreshed while we waited for the lock.
            if self._auth_token != token_before:
                return True
            self._refresh_state.active = True
            try:
                self._refresh_token_fn()
                return True
            except Exception:
                return False
            finally:
                self._refresh_state.active = False

    def refresh_now(self) -> bool:
        """Refresh the access token proactively (single-flight with 401 refreshes)."""
        return self._try_refresh_token(self._auth_token)

    def _execute_request(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        raw_body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_request_conversion: bool = False,
        skip_response_conversion: bool = False,
        with_headers: bool = False,
        _allow_refresh: bool = True,
    ) -> Any:
        """Execute a single HTTP request (no retry).

        With ``with_headers=True`` the result is ``(body, response headers)``.
        """
        auth_before = self._auth_token
        request_headers = self._build_headers(headers)

        # Prepare request body
        content: bytes | str | None = None
        json_body: Any = None

        if raw_body is not None:
            content = raw_body
        elif body is not None:
            json_body = convert_request(body) if not skip_request_conversion else body

        if self.config.debug_fn:
            self.config.debug_fn(f"{method} {url}", {"has_body": body is not None})

        try:
            response = self._client.request(
                method=method,
                url=url,
                headers=request_headers,
                json=json_body if json_body is not None else None,
                content=content if content is not None else None,
                # Passing timeout=None to httpx disables timeouts entirely; use
                # the client-level default instead so requests can never hang.
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.TimeoutException as e:
            raise TimeoutError(
                f"Request timed out after {timeout or self.config.timeout}s",
                timeout_seconds=timeout or self.config.timeout,
            ) from e
        except httpx.RequestError as e:
            raise NetworkError(f"Network request failed: {e}", cause=e) from e

        if self.config.debug_fn:
            self.config.debug_fn(f"Response: {response.status_code}", {"url": url})

        rate_limit = RateLimitInfo.from_headers(response.headers)
        if rate_limit is not None:
            self.rate_limit = rate_limit

        # Handle non-OK responses
        if not response.is_success:
            # On 401, attempt a one-time token refresh and replay the request.
            if (
                response.status_code == 401
                and _allow_refresh
                and self._refresh_token_fn is not None
                and not getattr(self._refresh_state, "active", False)
                and self._try_refresh_token(auth_before)
            ):
                return self._execute_request(
                    method,
                    url,
                    body=body,
                    raw_body=raw_body,
                    headers=headers,
                    timeout=timeout,
                    skip_request_conversion=skip_request_conversion,
                    skip_response_conversion=skip_response_conversion,
                    with_headers=with_headers,
                    _allow_refresh=False,
                )

            raise _error_for(response)

        data = _body_of(response)
        if not skip_response_conversion:
            data = convert_response(data)

        if with_headers:
            return data, response.headers
        return data

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        raw_body: bytes | str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_request_conversion: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
        idempotent: bool | None = None,
        with_headers: bool = False,
        skip_circuit_breaker: bool = False,
        ack: AckOperation | None = None,
    ) -> Any:
        """Make an HTTP request with retry and circuit breaker.

        ``idempotent`` overrides the method-based guess of whether a replay is
        safe. Worker acks (complete/fail/heartbeat) pass ``True``: they are
        POSTs, but lease-fenced on the server, so a replay answers 409 instead
        of acting twice and a lost ack can be retried instead of re-running the job.

        ``with_headers=True`` returns ``(body, response headers)`` instead of
        the body alone (list endpoints read ``X-Has-More`` from them).

        ``skip_circuit_breaker=True`` sends the request whatever the breaker
        says. Acks and heartbeats need that: held back for as long as the
        breaker stays open (30 s, the length of a default lease), every running
        job would lose its lease and every finished result would be lost.

        ``ack`` names the ack a request is, so that the refusal of a repeat
        counts as success when the first answer got lost.
        """
        url = self._build_url(path, params, skip_api_prefix)
        call = _Call(self.config, None if skip_circuit_breaker else self.circuit_breaker, ack)

        def execute() -> Any:
            attempt = call.begin()
            try:
                result = self._execute_request(
                    method,
                    url,
                    body=body,
                    raw_body=raw_body,
                    headers=headers,
                    timeout=call.timeout if timeout is None else timeout,
                    skip_request_conversion=skip_request_conversion,
                    skip_response_conversion=skip_response_conversion,
                    with_headers=with_headers,
                )
            except BaseException as e:
                call.end(attempt, e)
                if isinstance(e, Exception) and call.is_recorded(e):
                    return {"success": True}
                raise
            call.end(attempt, None)
            return result

        if skip_retry or call.skip_retry:
            return execute()

        def on_retry(attempt: int, error: Exception, delay: float) -> None:
            if self.config.debug_fn:
                self.config.debug_fn(
                    f"Retry attempt {attempt} after {delay:.1f}s",
                    {"error": str(error)},
                )

        return with_retry(
            execute,
            self.config.retry,
            on_retry,
            idempotent=(
                _is_idempotent(method, body, headers) if idempotent is None else idempotent
            ),
            # Acks and heartbeats: only the API can say what became of the job.
            also=is_no_verdict if skip_circuit_breaker else None,
        )

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
        with_headers: bool = False,
        skip_circuit_breaker: bool = False,
    ) -> Any:
        """Make a GET request (``with_headers=True``: ``(body, headers)``)."""
        return self.request(
            "GET",
            path,
            params=params,
            headers=headers,
            timeout=timeout,
            skip_api_prefix=skip_api_prefix,
            skip_response_conversion=skip_response_conversion,
            skip_retry=skip_retry,
            with_headers=with_headers,
            skip_circuit_breaker=skip_circuit_breaker,
        )

    def post(
        self,
        path: str,
        body: Any = None,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_request_conversion: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
        idempotent: bool | None = None,
        skip_circuit_breaker: bool = False,
        ack: AckOperation | None = None,
    ) -> Any:
        """Make a POST request."""
        return self.request(
            "POST",
            path,
            body=body,
            params=params,
            headers=headers,
            timeout=timeout,
            skip_api_prefix=skip_api_prefix,
            skip_request_conversion=skip_request_conversion,
            skip_response_conversion=skip_response_conversion,
            skip_retry=skip_retry,
            idempotent=idempotent,
            skip_circuit_breaker=skip_circuit_breaker,
            ack=ack,
        )

    def put(
        self,
        path: str,
        body: Any = None,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_request_conversion: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
    ) -> Any:
        """Make a PUT request."""
        return self.request(
            "PUT",
            path,
            body=body,
            params=params,
            headers=headers,
            timeout=timeout,
            skip_api_prefix=skip_api_prefix,
            skip_request_conversion=skip_request_conversion,
            skip_response_conversion=skip_response_conversion,
            skip_retry=skip_retry,
        )

    def patch(
        self,
        path: str,
        body: Any = None,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_request_conversion: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
    ) -> Any:
        """Make a PATCH request."""
        return self.request(
            "PATCH",
            path,
            body=body,
            params=params,
            headers=headers,
            timeout=timeout,
            skip_api_prefix=skip_api_prefix,
            skip_request_conversion=skip_request_conversion,
            skip_response_conversion=skip_response_conversion,
            skip_retry=skip_retry,
        )

    def delete(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        skip_api_prefix: bool = False,
        skip_response_conversion: bool = False,
        skip_retry: bool = False,
    ) -> Any:
        """Make a DELETE request."""
        return self.request(
            "DELETE",
            path,
            params=params,
            headers=headers,
            timeout=timeout,
            skip_api_prefix=skip_api_prefix,
            skip_response_conversion=skip_response_conversion,
            skip_retry=skip_retry,
        )

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def create_http_client(config: ResolvedConfig, circuit_breaker: CircuitBreaker) -> HttpClient:
    """Create an HTTP client instance."""
    return HttpClient(config, circuit_breaker)
