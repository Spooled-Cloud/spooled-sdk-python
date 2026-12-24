"""
Retry logic with exponential backoff.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from spooled.config import RetryConfig
from spooled.errors import RateLimitError, ServerError, SpooledError

T = TypeVar("T")

# ``Retry-After`` counts whole seconds, so settings that wait only milliseconds
# could never honour one: this much is always waited for.
MIN_SERVER_WAIT = 5.0


def should_retry(
    error: Exception,
    attempt: int,
    config: RetryConfig,
    idempotent: bool = True,
) -> bool:
    """Determine if a request should be retried based on the error.

    ``idempotent`` indicates whether replaying the request is safe. A rate
    limit (429) is always safe to retry because the server rejected the request
    before processing it -- except a plan-limit ``QUOTA_EXCEEDED`` 429, which
    will not clear for hours and so is never retried. For every other retryable
    condition (5xx, network, timeout, 408) a non-idempotent request is NOT
    retried, so a write that may have already reached the server is never
    silently duplicated.
    """
    if attempt > config.max_retries:
        return False

    # Always retry rate limit errors — the request was rejected, not processed.
    if isinstance(error, RateLimitError):
        return error.is_retryable()

    # Do not replay non-idempotent requests on ambiguous failures.
    if not idempotent:
        return False

    # Anything else is no answer and no network problem but a local mistake (a
    # body that cannot be encoded, a closed client): it would only repeat itself.
    return isinstance(error, SpooledError) and error.is_retryable()


def calculate_delay(
    attempt: int,
    config: RetryConfig,
    retry_after: int | None = None,
) -> float:
    """Calculate delay with exponential backoff and jitter.

    ``retry_after`` (the server's ``Retry-After``) is returned uncut: a request
    sent earlier than the server asked for is refused again.
    """
    if retry_after is not None and retry_after > 0:
        return float(retry_after)

    # Exponential backoff: base_delay * factor^(attempt-1)
    delay = config.base_delay * (config.factor ** (attempt - 1))
    delay = min(delay, config.max_delay)

    # Add jitter (up to 25% of delay)
    if config.jitter:
        jitter_range = delay * 0.25
        delay += random.uniform(0, jitter_range)

    return delay


class _Pauses:
    """Decides, for one call, whether and how long to wait before the next try."""

    def __init__(
        self,
        config: RetryConfig,
        on_retry: Callable[[int, Exception, float], None] | None,
        idempotent: bool,
        also: Callable[[Exception], bool] | None,
    ) -> None:
        self._config = config
        self._also = also
        self._on_retry = on_retry
        self._idempotent = idempotent
        self._attempt = 0
        # What the settings may wait altogether also bounds the waits the server
        # asks for. Beyond it the caller gets the error, with its
        # ``retry_after``, instead of a call that seems to hang.
        self._server_wait_left = max(config.max_delay * config.max_retries, MIN_SERVER_WAIT)

    def after(self, error: Exception) -> float | None:
        """Seconds to wait after ``error``, or None when it is final."""
        self._attempt += 1
        if not should_retry(error, self._attempt, self._config, self._idempotent) and not (
            self._also is not None
            and self._also(error)
            and self._attempt <= self._config.max_retries
        ):
            return None
        asked = 0
        if isinstance(error, (RateLimitError, ServerError)):
            asked = error.retry_after or 0
        if asked > 0 and getattr(error, "retry_after_sent", True):
            self._server_wait_left -= asked
            if self._server_wait_left < 0:
                return None
            delay = calculate_delay(self._attempt, self._config, asked)
        elif asked > 0:
            # A 429 without a Retry-After: the value is only a guess.
            delay = min(float(asked), self._config.max_delay)
        else:
            delay = calculate_delay(self._attempt, self._config)
        if self._on_retry:
            self._on_retry(self._attempt, error, delay)
        return delay


def with_retry(
    fn: Callable[[], T],
    config: RetryConfig,
    on_retry: Callable[[int, Exception, float], None] | None = None,
    idempotent: bool = True,
    also: Callable[[Exception], bool] | None = None,
) -> T:
    """
    Execute a function with retry logic.

    Args:
        fn: Function to execute
        config: Retry configuration
        on_retry: Optional callback called before each retry with (attempt, error, delay)
        idempotent: Whether the operation is safe to replay (see ``should_retry``)
        also: Names further errors after which to try again

    Returns:
        The result of the function

    Raises:
        The last exception if all retries are exhausted
    """
    pauses = _Pauses(config, on_retry, idempotent, also)
    while True:
        try:
            return fn()
        except Exception as e:
            delay = pauses.after(e)
            if delay is None:
                raise
        time.sleep(delay)


async def with_retry_async(
    fn: Callable[[], Awaitable[T]],
    config: RetryConfig,
    on_retry: Callable[[int, Exception, float], None] | None = None,
    idempotent: bool = True,
    also: Callable[[Exception], bool] | None = None,
) -> T:
    """
    Execute an async function with retry logic.

    Args:
        fn: Async function to execute
        config: Retry configuration
        on_retry: Optional callback called before each retry with (attempt, error, delay)
        idempotent: Whether the operation is safe to replay (see ``should_retry``)
        also: Names further errors after which to try again

    Returns:
        The result of the function

    Raises:
        The last exception if all retries are exhausted
    """
    pauses = _Pauses(config, on_retry, idempotent, also)
    while True:
        try:
            return await fn()
        except Exception as e:
            delay = pauses.after(e)
            if delay is None:
                raise
        await asyncio.sleep(delay)
