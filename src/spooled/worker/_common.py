"""Rules the sync and the async worker share.

Everything here is a plain decision about an error, a pause or a text. The two
workers differ only in how they wait.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Protocol

from spooled.errors import (
    CircuitBreakerOpenError,
    ConflictError,
    NetworkError,
    QuotaExceededError,
    RateLimitError,
    ServerError,
    SpooledError,
    TimeoutError,
    is_foreign_answer,
)
from spooled.types.jobs import CompleteJobParams
from spooled.utils.acks import (
    AckOperation,
    is_lease_lost,
    is_no_verdict,
    is_recorded,
    may_have_arrived,
)

# How long stop() waits for acks that are already in flight once the shutdown
# timeout is over, before it deregisters. Deregister does not requeue a job
# whose lease is still live, so anything this worker claimed has to be acked
# or failed first.
ACK_GRACE_SECONDS = 10.0

# Fail text for a job that is given back, because the worker stopped before its
# handler could start.
UNSTARTED_CLAIM_ERROR = "Worker stopped before the job started"

# Shortest time a heartbeat or an ack may wait for its answer.
MIN_ANSWER_SECONDS = 5.0
# So long a server may take for its answer although the lease is shorter.
SLOW_ANSWER_SECONDS = 10.0
# So many requests for one heartbeat or ack may wait for their answers at a time.
MAX_OPEN_TRIES = 4
# Longest pause between two tries of a heartbeat or an ack.
MAX_ACK_PAUSE = 5.0
# How often a 500 on an ack is taken for a passing problem (about 12 seconds).
MAX_REFUSED_ACKS = 6
# So many rate-limited claims in a row are waited out before they are reported.
MAX_QUIET_LIMITS = 3
# Longest pause between claims while they fail (unless poll_interval is longer).
MAX_CLAIM_PAUSE = 10.0
# A maintenance page may ask for hours; look again after a minute.
MAX_SERVER_PAUSE = 60.0
# The same warning is logged at most this often.
WARNING_INTERVAL = 60.0
# A renewal sent just when the lease ends comes too late.
MAX_HEARTBEAT_FRACTION = 0.9

# The worker that this thread or task works for: it runs a handler, renews a
# lease, or calls a listener from there. ``stop()`` must not wait in it, because
# the drain needs it.
running_for: ContextVar[object | None] = ContextVar("spooled_running_for", default=None)


# ─────────────────────────────────────────────────────────────────────────────
# What an error says about a job
# ─────────────────────────────────────────────────────────────────────────────


def is_unreachable(error: BaseException) -> bool:
    """The server is away or asked to come back later: the same request may work then."""
    if isinstance(error, (NetworkError, TimeoutError, CircuitBreakerOpenError)):
        return True
    if is_no_verdict(error):
        return True
    if isinstance(error, RateLimitError):
        return not isinstance(error, QuotaExceededError)
    if isinstance(error, ServerError):
        # 502 to 504, and the 52x of a CDN in front of the API. A 500 is an answer.
        return error.status_code > 501
    return isinstance(error, SpooledError) and error.status_code == 408


def may_pass(error: BaseException, attempt: int) -> bool:
    """Whether it makes sense to send the same ack again."""
    return is_unreachable(error) or (isinstance(error, ServerError) and attempt < MAX_REFUSED_ACKS)


def is_taken_away(error: BaseException) -> bool:
    """The API answered an ack that the job is not this worker's to settle any more."""
    return is_lease_lost(error) or (isinstance(error, ConflictError) and not is_no_verdict(error))


def is_refused_result(error: BaseException) -> bool:
    """The server read the result and will not take it, now or later.

    A 413 counts whoever sent it: the limit of a proxy is just as final.
    """
    return isinstance(error, SpooledError) and (
        error.status_code == 413
        or (error.status_code in (400, 422, 500) and not is_foreign_answer(error))
    )


# ─────────────────────────────────────────────────────────────────────────────
# Pauses
# ─────────────────────────────────────────────────────────────────────────────


def _asked_for(error: BaseException) -> float:
    """The ``Retry-After`` that the server sent with an error, 0 when it sent none."""
    if isinstance(error, RateLimitError):
        return float(error.retry_after) if error.retry_after_sent else 0.0
    return float(error.retry_after or 0) if isinstance(error, ServerError) else 0.0


def ack_pause(error: BaseException, attempt: int) -> float:
    """Pause before a heartbeat or an ack is sent again."""
    return _asked_for(error) or min(0.5 * 2 ** min(attempt - 1, 10), MAX_ACK_PAUSE)


def is_routine(error: BaseException, failures: int) -> bool:
    """Whether a failed claim is no news: a rate limit that clears after a few waits."""
    return (
        isinstance(error, RateLimitError)
        and not isinstance(error, QuotaExceededError)
        and failures <= MAX_QUIET_LIMITS
    )


def claim_pause(error: BaseException, failures: int, poll_interval: float) -> float:
    """Pause after the ``failures``-th failed claim in a row."""
    pause = min(
        poll_interval * 2 ** min(failures - 1, 20),
        max(poll_interval, MAX_CLAIM_PAUSE),
    )
    asked = _asked_for(error)
    # A request before a rate limit has cleared would only be refused again.
    return max(pause, asked if isinstance(error, RateLimitError) else min(asked, MAX_SERVER_PAUSE))


# ─────────────────────────────────────────────────────────────────────────────
# Heartbeats and acks
# ─────────────────────────────────────────────────────────────────────────────


class Leased(Protocol):
    lease_until: float | None
    settled: bool


class Tries:
    """When a heartbeat or an ack is sent again, and when nobody waits for it any more.

    A request without an answer may be on a dead connection, so after a while
    another one goes out. It goes out beside the first, which is not cut off: the
    server may only be slow, and every request would then end the same way.

    ``until`` is the last moment for another try, ``is_over`` tells that there
    shall be none any more, and ``on_error`` hears of each error that is not the
    end. The worker does the sending and the waiting.
    """

    def __init__(
        self,
        active: Leased,
        until: float,
        is_over: Callable[[], bool],
        on_error: Callable[[Exception], None],
    ) -> None:
        #: How many requests went out, how many of them wait for an answer, and
        #: when the last one was sent.
        self.count = 0
        self.open = 0
        self.sent_at = 0.0
        #: An earlier request may have reached the server although nobody heard of it.
        self.in_doubt = False
        self.error: Exception | None = None
        self._active = active
        self._until = until
        self._is_over = is_over
        self._on_error = on_error
        self._began = time.monotonic()
        self._next_at = 0.0

    def lease_end(self) -> float:
        """When the lease ends as far as this worker knows, but not after ``until``."""
        lease_until = self._active.lease_until
        return self._until if lease_until is None else min(lease_until, self._until)

    def patience(self) -> float:
        """Seconds until a request without an answer gets company."""
        raise NotImplementedError

    def may_pass(self, error: Exception) -> bool:
        """Whether to go on after ``error``."""
        raise NotImplementedError

    def pause(self, error: Exception) -> float:
        return ack_pause(error, self.count)

    def give_up_at(self) -> float:
        return max(self._until, self.sent_at + MIN_ANSWER_SECONDS)

    def is_due(self) -> bool:
        """Whether a request has to go out now. It counts as sent then."""
        now = time.monotonic()
        if self.count and (
            now < self._next_at
            or self._next_at > self._until
            or self.open >= MAX_OPEN_TRIES
            or self._is_over()
        ):
            return False
        self.in_doubt = self.in_doubt or self.open > 0
        self.count += 1
        self.open += 1
        self.sent_at = now
        self._next_at = now + self.patience()
        return True

    def wait(self) -> float | None:
        """How long to wait for an answer before ``is_due()`` again; None to give up."""
        now = time.monotonic()
        wake = now + 1.0  # is_over() may change
        if self._is_over():
            give_up = self.sent_at + MIN_ANSWER_SECONDS if self.open else now
        else:
            give_up = self.give_up_at()
            if self.open < MAX_OPEN_TRIES and self._next_at <= self._until:
                wake = min(wake, self._next_at)
        if now >= give_up:
            if self.error is None:
                waited = now - self._began
                self.error = TimeoutError(f"No answer within {waited:.1f}s", waited)
            return None
        return max(0.0, min(wake, give_up) - now)

    def failed(self, error: Exception) -> bool:
        """Note that a request ended with ``error``; returns whether to go on."""
        self.open -= 1
        self.error = error
        self.in_doubt = self.in_doubt or may_have_arrived(error)
        if not self.may_pass(error):
            return False
        now = time.monotonic()
        if now < self.lease_end() and not self._is_over():
            self._next_at = min(now + self.pause(error), self.lease_end())
        elif not self.open:
            return False
        self._on_error(error)
        return True


class Renewal(Tries):
    """The tries of one heartbeat.

    The server renews the lease when a heartbeat arrives, however late it answers.
    So with a short lease the next ones have to go out before the first is
    answered, and the lease counts as lost only when a server that is slow would
    have answered.
    """

    def __init__(
        self,
        active: Leased,
        lease: float,
        interval: float,
        is_over: Callable[[], bool],
        on_error: Callable[[Exception], None],
    ) -> None:
        slow = time.monotonic() + SLOW_ANSWER_SECONDS
        super().__init__(active, max(active.lease_until or 0.0, slow), is_over, on_error)
        self._lease = lease
        self._interval = interval

    def patience(self) -> float:
        return self._lease / 3

    def pause(self, error: Exception) -> float:
        return min(super().pause(error), self._interval)

    def may_pass(self, error: Exception) -> bool:
        # "already completed" is no news when the job's own ack is on its way.
        return not (is_lease_lost(error) or (self._active.settled and is_taken_away(error)))


class Settlement(Tries):
    """The tries of one ``complete`` or ``fail``.

    The result exists only here, so a server that is away for a moment must not
    cost it. What was sent is waited for as long as the client waits for any other
    answer: the lease may end meanwhile, but the server has decided by then.
    """

    def __init__(
        self,
        active: Leased,
        lease: float,
        operation: AckOperation,
        is_over: Callable[[], bool],
        on_error: Callable[[Exception], None],
    ) -> None:
        # Heartbeats that get through do not prolong this for ever.
        latest = time.monotonic() + max(lease, SLOW_ANSWER_SECONDS)
        super().__init__(active, latest, is_over, on_error)
        self._operation = operation

    def patience(self) -> float:
        return max(MIN_ANSWER_SECONDS, (self.lease_end() - time.monotonic()) / 2)

    def give_up_at(self) -> float:
        # Each request ends by itself, with the client's timeout.
        return math.inf if self.open else super().give_up_at()

    def is_proven(self) -> bool:
        """Whether the last refusal proves that an earlier request got through."""
        # Once the lease is over, a refused ``fail`` proves nothing any more.
        in_time = self._operation == "complete" or time.monotonic() < self.lease_end()
        return self.error is not None and is_recorded(
            self._operation, self.error, self.in_doubt and in_time
        )

    def may_pass(self, error: Exception) -> bool:
        if is_taken_away(error):
            # Perhaps by the request that is not answered yet.
            return self._operation == "fail" and self.open > 0 and not self.is_proven()
        return may_pass(error, self.count)


# ─────────────────────────────────────────────────────────────────────────────
# Handlers and results
# ─────────────────────────────────────────────────────────────────────────────


def is_coroutine_function(handler: Callable[..., Any]) -> bool:
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(
        getattr(handler, "__call__", None)  # noqa: B004 - an object with ``async def __call__``
    )


def describe_exception(error: BaseException) -> str:
    """The failure text for whatever a handler raised. Never raises itself."""
    try:
        text = str(error)
    except Exception:
        return f"{type(error).__name__} (its message cannot be shown)"
    if isinstance(error, Exception):
        return text
    # SystemExit, CancelledError...: the bare text ("3", "") would explain nothing.
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


class _Result(CompleteJobParams):
    # By default NaN and the infinities become ``null`` without a word.
    model_config = {"ser_json_inf_nan": "constants"}


def to_json_result(result: Any) -> Any:
    """``result`` as plain JSON values; raises ``ValueError`` when it has no JSON form."""
    plain = _Result(worker_id="-", result=result).model_dump(mode="json")["result"]
    json.dumps(plain, allow_nan=False).encode()
    return plain


# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────


class WarningLog:
    """Logs problems that repeat with every poll or heartbeat, but not every time."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._last: dict[tuple[str, type[BaseException], str], float] = {}
        # Re-entrant: a signal handler that calls stop() may interrupt warn().
        self._lock = threading.RLock()

    def warn(self, what: str, error: BaseException) -> None:
        # Not the message: it can differ every time (a duration, a request id).
        key = (what, type(error), str(getattr(error, "code", "")))
        now = time.monotonic()
        with self._lock:
            self._last = {k: at for k, at in self._last.items() if now - at < WARNING_INTERVAL}
            if key in self._last:
                return
            self._last[key] = now
        self._logger.warning("%s: %s: %s", what, type(error).__name__, describe_exception(error))
