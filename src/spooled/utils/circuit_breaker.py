"""
Circuit breaker implementation for resilient API calls.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

from spooled.config import CircuitBreakerConfig
from spooled.errors import CircuitBreakerOpenError, RateLimitError, SpooledError

T = TypeVar("T")


class CircuitState(Enum):
    """Circuit breaker states."""

    CLOSED = "CLOSED"  # Normal operation
    OPEN = "OPEN"  # Rejecting requests
    HALF_OPEN = "HALF_OPEN"  # Testing recovery


def is_outage(error: BaseException) -> bool:
    """Whether an error says that the API or the network is unhealthy.

    Network errors, timeouts, 5xx and 408. A 429 is the API working as designed.
    Errors that did not come from a request (a body that cannot be encoded, a
    closed client) say nothing about the API.
    """
    return (
        isinstance(error, SpooledError)
        and error.is_retryable()
        and not isinstance(error, RateLimitError)
    )


@dataclass
class _Attempt:
    """One request that the breaker let through."""

    period: int
    is_probe: bool


class CircuitBreaker:
    """
    Circuit breaker implementation.

    Prevents cascading failures by tracking error rates and
    temporarily blocking requests when failure threshold is exceeded.
    """

    def __init__(self, config: CircuitBreakerConfig) -> None:
        self.config = config
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time: float | None = None
        # On the monotonic clock: setting the system clock must not matter.
        self._opened_at = 0.0
        # Goes up with every state change. A request that ends in another period
        # than it began in is old news.
        self._period = 0
        # Requests on the wire that test the API in the half-open state.
        self._probes = 0
        self._lock = threading.Lock()

    def get_state(self) -> CircuitState:
        """Get current circuit breaker state."""
        with self._lock:
            return self._get_state_unlocked()

    def _get_state_unlocked(self) -> CircuitState:
        """Get state without acquiring lock (must be called with lock held)."""
        if self._state == CircuitState.OPEN:
            # Check if timeout has elapsed
            if time.monotonic() - self._opened_at >= self.config.timeout:
                self._change_state(CircuitState.HALF_OPEN)
        return self._state

    def _change_state(self, state: CircuitState) -> None:
        """Must be called with the lock held."""
        self._state = state
        self._period += 1
        self._probes = 0
        self._success_count = 0
        if state == CircuitState.OPEN:
            self._opened_at = time.monotonic()
        elif state == CircuitState.CLOSED:
            self._failure_count = 0

    def _is_allowed_unlocked(self) -> bool:
        state = self._get_state_unlocked()
        if state == CircuitState.HALF_OPEN:
            # As many requests at a time as can still close the circuit.
            return self._probes < self.config.success_threshold - self._success_count
        return state == CircuitState.CLOSED

    def is_allowed(self) -> bool:
        """Check if requests are allowed."""
        if not self.config.enabled:
            return True

        with self._lock:
            return self._is_allowed_unlocked()

    def record_success(self) -> None:
        """Record a successful request."""
        if not self.config.enabled:
            return

        with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self.config.success_threshold:
                    self._change_state(CircuitState.CLOSED)
            elif self._state == CircuitState.CLOSED:
                # Reset failure count on success
                self._failure_count = 0

    def record_failure(self, error: Exception) -> None:
        """Record a failed request."""
        if not self.config.enabled:
            return

        if not is_outage(error):
            return

        with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.time()

            if self._state == CircuitState.HALF_OPEN:
                # Any failure in half-open state trips the breaker
                self._change_state(CircuitState.OPEN)
            elif self._state == CircuitState.CLOSED:
                if self._failure_count >= self.config.failure_threshold:
                    self._change_state(CircuitState.OPEN)

    def reset(self) -> None:
        """Reset circuit breaker to closed state."""
        with self._lock:
            self._change_state(CircuitState.CLOSED)
            self._last_failure_time = None

    def begin(self) -> _Attempt:
        """Let one request through, or raise ``CircuitBreakerOpenError``.

        Hand the result to :meth:`end` when the request is over.
        """
        with self._lock:
            if self.config.enabled and not self._is_allowed_unlocked():
                raise CircuitBreakerOpenError(
                    f"Circuit breaker is open. Will retry after {self.config.timeout}s"
                )
            is_probe = self._state == CircuitState.HALF_OPEN
            if is_probe:
                self._probes += 1
            return _Attempt(self._period, is_probe)

    def end(self, attempt: _Attempt, error: BaseException | None) -> None:
        """Record how a request ended that :meth:`begin` let through."""
        with self._lock:
            if attempt.period != self._period:
                return
            if attempt.is_probe:
                self._probes -= 1
        if error is None:
            self.record_success()
        elif isinstance(error, Exception):  # not a cancellation or Ctrl+C
            self.record_failure(error)

    def release(self, attempt: _Attempt) -> None:
        """End a request without judging it."""
        with self._lock:
            if attempt.is_probe and attempt.period == self._period:
                self._probes -= 1

    def execute(self, fn: Callable[[], T]) -> T:
        """Execute a function with circuit breaker protection."""
        attempt = self.begin()
        try:
            result = fn()
        except BaseException as e:
            self.end(attempt, e)
            raise
        self.end(attempt, None)
        return result

    def get_stats(self) -> dict[str, Any]:
        """Get circuit breaker statistics."""
        with self._lock:
            return {
                "state": self._get_state_unlocked().value,
                "failure_count": self._failure_count,
                "success_count": self._success_count,
                "last_failure_time": self._last_failure_time,
                "config": {
                    "enabled": self.config.enabled,
                    "failure_threshold": self.config.failure_threshold,
                    "success_threshold": self.config.success_threshold,
                    "timeout": self.config.timeout,
                },
            }


def create_circuit_breaker(config: CircuitBreakerConfig) -> CircuitBreaker:
    """Create a circuit breaker instance."""
    return CircuitBreaker(config)
